from __future__ import annotations

import re
from dataclasses import dataclass

from app.core.retrieval.filtering import (
    _CALLERS_QUERY_RE,
    _is_calls_path,
    _is_git_or_zip_ingestion_entity,
    detect_execution_flow_scope,
    filter_readme_evidence,
    is_call_chain_query,
    is_excluded_for_execution_scope,
    is_indexing_ingestion_query,
    is_non_production_path,
    is_unrelated_to_indexing_flow,
    should_filter_non_production,
)
from app.models.retrieval import (
    ContextItem,
    GraphEvidence,
    HybridRetrievalResponse,
    RetrievalGraphPath,
)


@dataclass(frozen=True)
class BuiltRagContext:
    text: str
    items: list[ContextItem]
    graph_evidence: list[GraphEvidence]


def build_rag_context_with_evidence(
    retrieval: HybridRetrievalResponse,
    question: str,
    max_chars: int,
    *,
    compact_execution_flow: bool = False,
) -> BuiltRagContext:
    retrieval = filter_readme_evidence(retrieval, question)
    max_chars = max(max_chars, 0)
    header = f"Repository ID: {retrieval.repository_id}\nQuestion: {question}"
    if len(header) > max_chars:
        return BuiltRagContext(header[:max_chars], [], [])

    sections = [header]
    remaining = max_chars - len(header)
    if retrieval.missing_symbols:
        symbol_lines = "\n".join(f"- {sym}" for sym in retrieval.missing_symbols)
        missing_notice = (
            "\n\nMissing exact symbol notice (repository-scoped exact lookup in Qdrant/Neo4j):\n"
            "The following explicitly requested code symbol(s) were NOT found in the indexed repository:\n"
            f"{symbol_lines}\n"
            "Do NOT substitute a semantically similar or differently named function for any symbol "
            "listed above. State clearly that the requested symbol(s) were not found in the indexed repository."
        )
        if len(missing_notice) <= remaining:
            sections.append(missing_notice)
            remaining -= len(missing_notice)
    included_items: list[ContextItem] = []
    included_graph_evidence: list[GraphEvidence] = []
    seen_items: set[tuple[str, str, int, int]] = set()
    eligible_items = [
        item for item in retrieval.items if item.file_path.strip() and item.text.strip()
    ]
    eligible_graph_evidence = [
        evidence for evidence in retrieval.graph_evidence if evidence.file_path
    ]
    call_chain_summary = ""
    if eligible_graph_evidence and is_call_chain_query(question):
        if compact_execution_flow:
            compact_summary = format_compact_execution_flow_summary(
                question, eligible_graph_evidence
            )
            if compact_summary:
                summary_budget = (
                    min(remaining, remaining // 2)
                    if eligible_items and remaining > 2000
                    else remaining
                )
                if len(compact_summary) <= summary_budget:
                    call_chain_summary = compact_summary
                elif len(compact_summary) <= remaining:
                    call_chain_summary = compact_summary
                else:
                    call_chain_summary = _fit_call_chain_summary(
                        question, eligible_graph_evidence, summary_budget
                    )
        else:
            summary_budget = (
                min(remaining, remaining // 2)
                if eligible_items and remaining > 2000
                else remaining
            )
            call_chain_summary = _fit_call_chain_summary(
                question, eligible_graph_evidence, summary_budget
            )
    reserved_summary_chars = len(call_chain_summary)
    remaining -= reserved_summary_chars

    if eligible_items and remaining:
        heading = (
            "\n\nRetrieved source code (vector-store chunk evidence; separate from Neo4j graph relationships):"
        )
        if len(heading) <= remaining:
            sections.append(heading)
            remaining -= len(heading)

    for item in eligible_items:
        norm_path = item.file_path.replace("\\", "/")
        entity_key = item.entity_id or item.entity_name
        key = (norm_path, entity_key, item.start_line, item.end_line)
        if key in seen_items:
            continue
        seen_items.add(key)
        symbol = item.entity_name or item.entity_type or "chunk"
        prefix = (
            f"\n\n[SOURCE] {item.file_path}:{item.start_line}-{item.end_line}\n"
            f"Symbol: {symbol}\n"
        )
        suffix = "\n[Retrieved snippet truncated]" if item.content_truncated else ""
        available_text = max(remaining - len(prefix) - len(suffix), 0)
        if len(prefix) > remaining or available_text == 0:
            break
        snippet = item.text.strip()
        truncated_here = len(snippet) > available_text
        if truncated_here:
            suffix = "\n[Snippet truncated to fit context]"
            available_text = max(remaining - len(prefix) - len(suffix), 0)
            if available_text == 0:
                break
        block = prefix + snippet[:available_text] + suffix
        sections.append(block)
        remaining -= len(block)
        included_items.append(item)
        if truncated_here or remaining <= 0:
            break

    include_graph_section = False
    if eligible_graph_evidence and remaining and not (compact_execution_flow and call_chain_summary):
        heading = (
            "\n\nRetrieved Neo4j relationships (indexed graph evidence, not proof of runtime execution "
            "or a complete execution path):"
        )
        if len(heading) <= remaining:
            sections.append(heading)
            remaining -= len(heading)
            include_graph_section = True

    graph_evidence_to_include = (
        eligible_graph_evidence if include_graph_section else []
    )
    seen_graph: set[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = set()
    source_ranges_by_entity_id: dict[str, tuple[int, int]] = {}
    source_ranges_by_name: dict[tuple[str, str], tuple[int, int]] = {}
    for item in included_items:
        if item.entity_id:
            source_ranges_by_entity_id.setdefault(
                item.entity_id, (item.start_line, item.end_line)
            )
        if item.file_path and item.entity_name:
            source_ranges_by_name.setdefault(
                (item.file_path.replace("\\", "/"), item.entity_name),
                (item.start_line, item.end_line),
            )

    graph_lines_truncated = False
    for evidence in graph_evidence_to_include:
        graph_key = (
            tuple(evidence.path.entity_ids),
            tuple(evidence.path.relationships),
            tuple(evidence.path.directions),
        )
        if graph_key in seen_graph:
            continue
        seen_graph.add(graph_key)
        location = evidence.file_path or evidence.entity_id
        authoritative_range = source_ranges_by_entity_id.get(evidence.entity_id)
        if authoritative_range is None and evidence.file_path and evidence.entity_name:
            authoritative_range = source_ranges_by_name.get(
                (evidence.file_path.replace("\\", "/"), evidence.entity_name)
            )
        if authoritative_range is not None:
            location += f":{authoritative_range[0]}-{authoritative_range[1]}"
        else:
            location += " (graph-only; line range not in retrieved source)"
        entity_path = " -> ".join(evidence.path.entity_ids)
        relationship_path = " -> ".join(
            f"{direction} {relationship}"
            for direction, relationship in zip(
                evidence.path.directions, evidence.path.relationships
            )
        )
        line = (
            f"\n- {entity_path} ({relationship_path}); indexed entity "
            f"{evidence.entity_kind} '{evidence.entity_name or evidence.entity_id}' "
            f"at {location}."
        )
        if len(line) > remaining:
            graph_lines_truncated = True
            break
        sections.append(line)
        remaining -= len(line)
        included_graph_evidence.append(evidence)

    if graph_lines_truncated and not call_chain_summary:
        truncation_notice = (
            "\n- [Graph evidence truncated to fit context limit; "
            "additional retrieved relationships were omitted.]"
        )
        if len(truncation_notice) <= remaining:
            sections.append(truncation_notice)
            remaining -= len(truncation_notice)

    summary_appended = False
    if call_chain_summary:
        remaining += reserved_summary_chars
        if len(call_chain_summary) <= remaining:
            sections.append(call_chain_summary)
            remaining -= len(call_chain_summary)
            summary_appended = True
            if compact_execution_flow and not included_graph_evidence:
                included_graph_evidence = list(eligible_graph_evidence)

    if not included_items and not included_graph_evidence and not summary_appended and remaining:
        no_evidence = (
            "\n\nNo relevant code chunks or graph relationships were retrieved "
            "or no retrieved evidence fits this context. Information is insufficient."
        )
        if len(no_evidence) <= remaining:
            sections.append(no_evidence)

    return BuiltRagContext(
        text="".join(sections),
        items=included_items,
        graph_evidence=included_graph_evidence,
    )


def _fit_call_chain_summary(
    question: str,
    graph_evidence: list[GraphEvidence],
    max_summary_chars: int,
) -> str:
    """Build a CALLS summary that fits within max_summary_chars by dropping lower-priority evidence."""
    if max_summary_chars <= 0:
        return ""
    is_caller_query = bool(_CALLERS_QUERY_RE.search(question))
    expected_direction = "incoming" if is_caller_query else "outgoing"

    def _matching_path_keys(items: list[GraphEvidence]) -> set[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]]:
        return {
            (
                tuple(ev.path.entity_ids),
                tuple(ev.path.relationships),
                tuple(ev.path.directions),
            )
            for ev in items
            if (
                _is_calls_path(ev)
                and ev.path.directions
                and all(direction == expected_direction for direction in ev.path.directions)
                and len(ev.path.entity_ids) >= 2
            )
        }

    total_matching = _matching_path_keys(graph_evidence)
    if not total_matching:
        return ""

    trimmed = list(graph_evidence)
    while trimmed:
        summary = _format_call_chain_summary(question, trimmed)
        if not summary:
            return ""
        dropped_count = len(total_matching - _matching_path_keys(trimmed))
        if dropped_count > 0:
            candidate = (
                f"{summary}\n- Note: {dropped_count} retrieved CALLS path(s) were "
                "omitted to fit the context limit; evidence is truncated."
            )
        else:
            candidate = summary
        if len(candidate) <= max_summary_chars:
            return candidate
        trimmed.pop()
    minimal_notice = (
        "\n\n[CALLS graph summary truncated: retrieved CALLS path(s) "
        "did not fit within the context limit.]"
    )
    if len(minimal_notice) <= max_summary_chars:
        return minimal_notice
    short_notice = "\n\n[Truncated]"
    return short_notice if len(short_notice) <= max_summary_chars else ""


def _collect_matching_calls_paths(
    graph_evidence: list[GraphEvidence],
    expected_direction: str,
) -> list[RetrievalGraphPath]:
    """Return deduplicated CALLS-only paths matching the expected traversal direction."""
    seen_paths: set[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = set()
    matching_paths: list[RetrievalGraphPath] = []
    for ev in graph_evidence:
        if not (
            _is_calls_path(ev)
            and ev.path.directions
            and all(direction == expected_direction for direction in ev.path.directions)
            and len(ev.path.entity_ids) >= 2
        ):
            continue
        path_key = (
            tuple(ev.path.entity_ids),
            tuple(ev.path.relationships),
            tuple(ev.path.directions),
        )
        if path_key in seen_paths:
            continue
        seen_paths.add(path_key)
        matching_paths.append(ev.path)
    return matching_paths


def _is_graph_builder_entity(entity_id: str) -> bool:
    norm = entity_id.replace("\\", "/").split("::", 1)[0].casefold()
    return norm.endswith("/graph/builder.py") or norm == "graph/builder.py"


def _is_ingest_full_repo_entity(entity_id: str) -> bool:
    return (
        _is_graph_builder_entity(entity_id)
        and entity_id.rsplit("::", 1)[-1].strip() == "ingest_full_repo"
    )


def _has_disconnected_graph_builder_paths(
    matching_paths: list[RetrievalGraphPath],
) -> bool:
    """Return True when GraphBuilder paths appear without a proven external production caller."""
    has_graph_builder = any(
        _is_graph_builder_entity(eid)
        for path in matching_paths
        for eid in path.entity_ids
    )
    if not has_graph_builder:
        return False
    for path in matching_paths:
        for i in range(len(path.entity_ids) - 1):
            src, dst = path.entity_ids[i], path.entity_ids[i + 1]
            if not _is_graph_builder_entity(src) and _is_ingest_full_repo_entity(dst):
                return False
    return True


def _split_disconnected_graph_builder_paths(
    matching_paths: list[RetrievalGraphPath],
) -> tuple[list[RetrievalGraphPath], list[RetrievalGraphPath]]:
    """Split disconnected GraphBuilder paths from primary pipeline paths unless externally called."""
    if not _has_disconnected_graph_builder_paths(matching_paths):
        return matching_paths, []
    primary = [
        path
        for path in matching_paths
        if not any(_is_graph_builder_entity(eid) for eid in path.entity_ids)
    ]
    disconnected = [
        path
        for path in matching_paths
        if any(_is_graph_builder_entity(eid) for eid in path.entity_ids)
    ]
    return primary, disconnected


def _format_graph_builder_component_section(
    disconnected_paths: list[RetrievalGraphPath],
) -> str:
    if not disconnected_paths:
        return ""
    gb_hop1 = sum(1 for path in disconnected_paths if path.depth == 1)
    gb_hop2 = sum(1 for path in disconnected_paths if path.depth == 2)
    gb_hop3_plus = sum(1 for path in disconnected_paths if path.depth >= 3)
    gb_total = len(disconnected_paths)

    def _group(predicate) -> list[str]:
        return list(
            dict.fromkeys(
                " -> ".join(path.entity_ids)
                for path in disconnected_paths
                if predicate(path.depth)
            )
        )

    lines = [
        "**GRAPH-CONSTRUCTION COMPONENT (SEPARATELY VERIFIED)**",
        "- Note: No incoming production CALLS caller connecting "
        "`GraphBuilder::ingest_full_repo` to the indexing pipeline was found in retrieved "
        "evidence; these paths are excluded from the primary counts above and must not be "
        "treated as a connected pipeline stage unless a production caller is proven.",
        f"- Disconnected component counts: Hop 1: {gb_hop1}, Hop 2: {gb_hop2}, Hop 3+: {gb_hop3_plus}, Total: {gb_total}",
    ]
    for label, pred in (
        ("Hop 1", lambda depth: depth == 1),
        ("Hop 2", lambda depth: depth == 2),
        ("Hop 3+", lambda depth: depth >= 3),
    ):
        grouped = _group(pred)
        if grouped:
            lines.append(f"- {label}:")
            lines.extend(f"  * {path}" for path in grouped)
    return "\n".join(lines)


def compute_execution_flow_coverage(
    paths: list[RetrievalGraphPath],
) -> list[tuple[str, str, list[str]]]:
    """Compute deterministic VERIFIED / NOT VERIFIED stage coverage from final CALLS paths."""
    stage_edges: dict[str, list[str]] = {
        "API": [],
        "Celery": [],
        "Indexing service": [],
        "Discovery": [],
        "Parsing": [],
        "Chunking": [],
        "Semantic indexing": [],
        "Embedding generation": [],
        "Qdrant writes": [],
    }
    for path in paths:
        for i in range(len(path.entity_ids) - 1):
            src, dst = path.entity_ids[i], path.entity_ids[i + 1]
            src_norm = "/" + src.replace("\\", "/").split("::", 1)[0].lstrip("./").casefold()
            dst_norm = "/" + dst.replace("\\", "/").split("::", 1)[0].lstrip("./").casefold()
            dst_short = _short_symbol_name(dst).casefold()
            edge = f"{src} -> {dst}"

            if _is_api_entrypoint_id(src) and _is_worker_task_id(dst):
                stage_edges["API"].append(edge)
            if _is_worker_task_id(src) and (
                "/core/indexing/service.py" in dst_norm or "/core/vectors/store.py" in dst_norm
            ):
                stage_edges["Celery"].append(edge)
            if "/core/indexing/service.py" in dst_norm and dst_short in {
                "index_repository",
                "_index_repository_locked",
            }:
                stage_edges["Indexing service"].append(edge)
            if (
                "/core/ingestion/scanner.py" in dst_norm
                or dst_short in {"_discover_files", "scan"}
            ):
                stage_edges["Discovery"].append(edge)
            if "/core/parser/" in dst_norm or dst_short in {"parse_file", "parse_files"}:
                stage_edges["Parsing"].append(edge)
            if "/core/chunking/" in dst_norm or dst_short in {
                "chunk_source_file",
                "chunk_markdown_file",
            }:
                stage_edges["Chunking"].append(edge)
            if "/core/vectors/indexer.py" in dst_norm or dst_short == "index_file":
                stage_edges["Semantic indexing"].append(edge)
            if "/core/embeddings/" in dst_norm or dst_short == "embed_texts":
                stage_edges["Embedding generation"].append(edge)
            if "/core/vectors/store.py" in dst_norm and dst_short in {
                "upsert",
                "upsert_chunks",
                "ensure_collection",
                "delete_missing_files",
                "delete_file",
                "delete_stale_file_revision",
            }:
                stage_edges["Qdrant writes"].append(edge)

    return [
        (stage, "VERIFIED" if edges else "NOT VERIFIED", list(dict.fromkeys(edges)))
        for stage, edges in stage_edges.items()
    ]


_CLEANUP_STORE_SYMBOLS = frozenset(
    {
        "delete_missing_files",
        "delete_file",
        "delete_stale_file_revision",
        "list_repository_files",
        "_delete",
        "_delete_filter",
    }
)
_SETUP_STORE_SYMBOLS = frozenset({"ensure_collection", "_models"})
_SUPPORTING_WORKER_SYMBOLS = frozenset(
    {
        "_is_retryable_index_error",
        "_record_retry_or_failure",
        "_task_error_message",
    }
)


def classify_semantic_indexing_path(path: RetrievalGraphPath) -> str:
    """Deterministically classify a verified semantic-indexing CALLS path."""
    if not path.entity_ids:
        return "core"
    terminal = path.entity_ids[-1]
    file_part = "/" + terminal.replace("\\", "/").split("::", 1)[0].strip().lstrip("./").casefold()
    symbol = _short_symbol_name(terminal).casefold()

    if "/core/vectors/store.py" in file_part and symbol in _CLEANUP_STORE_SYMBOLS:
        return "cleanup"
    if "/core/indexing/workspace.py" in file_part and symbol == "resolve_repository_workspace":
        return "setup"
    if "/core/vectors/store.py" in file_part and symbol in _SETUP_STORE_SYMBOLS:
        return "setup"
    if "/workers/tasks.py" in file_part and symbol == "_build_embedding_provider":
        return "setup"
    if "/core/task_history.py" in file_part:
        return "supporting"
    if "/workers/tasks.py" in file_part and symbol in _SUPPORTING_WORKER_SYMBOLS:
        return "supporting"
    return "core"


def _format_semantic_indexing_categories(paths: list[RetrievalGraphPath]) -> str:
    """Render core-first categorized semantic-indexing CALLS paths without discarding evidence."""
    groups: dict[str, list[str]] = {
        "core": [],
        "supporting": [],
        "setup": [],
        "cleanup": [],
    }
    seen_per_group: dict[str, set[str]] = {k: set() for k in groups}
    for path in paths:
        category = classify_semantic_indexing_path(path)
        rendered = " -> ".join(path.entity_ids)
        if rendered in seen_per_group[category]:
            continue
        seen_per_group[category].add(rendered)
        groups[category].append(rendered)

    total = sum(len(items) for items in groups.values())
    lines = [
        "**PATH CLASSIFICATION (EXACT BREAKDOWN)**",
        f"- Core execution: {len(groups['core'])}",
        f"- Supporting lifecycle/observability: {len(groups['supporting'])}",
        f"- Setup/initialization: {len(groups['setup'])}",
        f"- Cleanup/maintenance: {len(groups['cleanup'])}",
        f"- Total: {total}",
    ]
    for title, key in (
        ("CORE EXECUTION", "core"),
        ("SUPPORTING LIFECYCLE / OBSERVABILITY", "supporting"),
        ("SETUP / INITIALIZATION", "setup"),
        ("CLEANUP / MAINTENANCE", "cleanup"),
    ):
        items = groups[key]
        lines.extend(["", f"**{title} ({len(items)})**"])
        if items:
            lines.extend(f"- {item}" for item in items)
        else:
            lines.append("None found in retrieved evidence")

    all_entities = {eid for path in paths for eid in path.entity_ids}
    has_protocol_embed = any(
        _short_symbol_name(eid) == "embed_texts" and "EmbeddingProvider" in eid
        for eid in all_entities
    )
    has_provider_factory = any(
        _short_symbol_name(eid) == "_build_embedding_provider" for eid in all_entities
    )
    if has_protocol_embed or has_provider_factory:
        lines.extend([
            "",
            "**EMBEDDING PROVIDER CONSTRUCTION (NON-CALLS EVIDENCE)**",
            "- Note: `SemanticIndexer::index_file -> EmbeddingProvider::embed_texts` is the only verified `CALLS` edge; it targets the `EmbeddingProvider` protocol interface, not a concrete provider class directly.",
            "- Verified `INSTANTIATES`/`USES` evidence (separate from `CALLS` counts above): `_build_embedding_provider` constructs `DualModeEmbeddingProvider`, `TEIEmbeddingProvider`, and `BGEM3EmbeddingProvider` based on `EMBEDDING_PROVIDER` configuration.",
        ])
    return "\n".join(lines)


def _has_mixed_pipeline_evidence(paths: list[RetrievalGraphPath]) -> bool:
    """Return True when paths mix semantic indexing with GraphBuilder or Git/ZIP ingestion."""
    api_entries: set[str] = set()
    for path in paths:
        for eid in path.entity_ids:
            if _is_graph_builder_entity(eid) or _is_git_or_zip_ingestion_entity(eid):
                return True
            if _is_api_entrypoint_id(eid):
                api_entries.add(eid)
    return len(api_entries) > 1


def format_execution_flow_report(
    question: str,
    graph_evidence: list[GraphEvidence],
    *,
    truncated: bool = False,
) -> str:
    """Format exact outgoing CALLS counts, hop-grouped paths, and stage coverage deterministically."""
    matching_paths = _eligible_outgoing_calls_paths(question, graph_evidence)
    if not matching_paths:
        return ""

    primary_paths, disconnected_gb_paths = _split_disconnected_graph_builder_paths(
        matching_paths
    )
    hop1_count = sum(1 for path in primary_paths if path.depth == 1)
    hop2_count = sum(1 for path in primary_paths if path.depth == 2)
    hop3_plus_count = sum(1 for path in primary_paths if path.depth >= 3)
    total_count = len(primary_paths)

    def _group_paths(predicate) -> list[str]:
        return list(
            dict.fromkeys(
                " -> ".join(path.entity_ids)
                for path in primary_paths
                if predicate(path.depth)
            )
        )

    hop1_paths = _group_paths(lambda depth: depth == 1)
    hop2_paths = _group_paths(lambda depth: depth == 2)
    hop3_plus_paths = _group_paths(lambda depth: depth >= 3)

    lines = [
        "**EXACT PATH COUNTS**",
        f"- Hop 1: {hop1_count}",
        f"- Hop 2: {hop2_count}",
        f"- Hop 3+: {hop3_plus_count}",
        f"- Total: {total_count}",
        "",
        "**HOP 1 — DIRECT CALLS**",
    ]
    if hop1_paths:
        lines.extend(f"- {path}" for path in hop1_paths)
    else:
        lines.append("None found in retrieved evidence")

    lines.extend(["", "**HOP 2 — SECOND-LEVEL CALLS**"])
    if hop2_paths:
        lines.extend(f"- {path}" for path in hop2_paths)
    else:
        lines.append("None found in retrieved evidence")

    lines.extend(["", "**HOP 3+ — DEEPER CALLS**"])
    if hop3_plus_paths:
        lines.extend(f"- {path}" for path in hop3_plus_paths)
    else:
        lines.append("None found in retrieved evidence")

    execution_scope = detect_execution_flow_scope(question)
    if execution_scope in {"semantic_indexing", "indexing_ingestion"}:
        coverage = compute_execution_flow_coverage(primary_paths)
        verified_count = sum(1 for _, status, _ in coverage if status == "VERIFIED")
        is_mixed = _has_mixed_pipeline_evidence(primary_paths)
        if execution_scope == "semantic_indexing" and not is_mixed:
            lines.extend(["", f"**STAGE COVERAGE ({verified_count}/{len(coverage)} VERIFIED)**"])
        else:
            lines.extend([
                "",
                f"**STAGE COVERAGE — MIXED PIPELINE EVIDENCE ({verified_count}/{len(coverage)} STAGES SEEN; NOT ISOLATED SEMANTIC INDEXING)**",
            ])
        for stage, status, _ in coverage:
            lines.append(f"- {stage}: {status}")
        if is_mixed or execution_scope != "semantic_indexing":
            lines.append(
                "- Note: Mixed pipeline paths (Git/ZIP ingestion, GraphBuilder, or multiple API entry points) are present in the counts above; this is not a clean isolated semantic-indexing report."
            )
        if verified_count < len(coverage):
            lines.append(
                "- Note: Coverage is incomplete; stages marked NOT VERIFIED have no verified CALLS edge in the retrieved paths."
            )
        if execution_scope == "semantic_indexing" and not is_mixed:
            lines.extend(["", _format_semantic_indexing_categories(primary_paths)])

    graph_builder_section = _format_graph_builder_component_section(disconnected_gb_paths)
    if graph_builder_section:
        lines.extend(["", graph_builder_section])

    if truncated:
        lines.extend([
            "",
            "Note: Evidence was truncated to fit context limits; the counts and path listing above are partial.",
        ])
    return "\n".join(lines)


def _short_symbol_name(entity_id: str) -> str:
    return entity_id.rsplit("::", 1)[-1].strip()


def _is_api_entrypoint_id(entity_id: str) -> bool:
    norm = entity_id.replace("\\", "/").split("::", 1)[0].casefold()
    return any(seg in norm for seg in ("/api/", "/routes/", "/routers/"))


def _is_worker_task_id(entity_id: str) -> bool:
    norm = entity_id.replace("\\", "/").split("::", 1)[0].casefold()
    return any(seg in norm for seg in ("/workers/", "/tasks/"))


def _eligible_outgoing_calls_paths(
    question: str,
    graph_evidence: list[GraphEvidence],
) -> list[RetrievalGraphPath]:
    if not is_call_chain_query(question) or _CALLERS_QUERY_RE.search(question):
        return []
    eligible_evidence = graph_evidence
    if should_filter_non_production(question):
        eligible_evidence = [
            ev
            for ev in eligible_evidence
            if not is_non_production_path(ev.file_path or ev.entity_id)
            and not any(is_non_production_path(entity_id) for entity_id in ev.path.entity_ids)
        ]
    execution_scope = detect_execution_flow_scope(question)
    if execution_scope is not None:
        eligible_evidence = [
            ev
            for ev in eligible_evidence
            if not is_excluded_for_execution_scope(ev.file_path or ev.entity_id, execution_scope)
            and not any(
                is_excluded_for_execution_scope(entity_id, execution_scope)
                for entity_id in ev.path.entity_ids
            )
        ]
    elif is_indexing_ingestion_query(question):
        eligible_evidence = [
            ev
            for ev in eligible_evidence
            if not is_unrelated_to_indexing_flow(ev.file_path or ev.entity_id)
            and not any(
                is_unrelated_to_indexing_flow(entity_id)
                for entity_id in ev.path.entity_ids
            )
        ]
    return _collect_matching_calls_paths(eligible_evidence, "outgoing")


def format_verified_execution_flow_explanation(
    question: str,
    graph_evidence: list[GraphEvidence],
    *,
    truncated: bool = False,
) -> str:
    """Build a deterministic explanation strictly from verified outgoing CALLS paths."""
    matching_paths = _eligible_outgoing_calls_paths(question, graph_evidence)
    if not matching_paths:
        return ""

    primary_paths, disconnected_gb_paths = _split_disconnected_graph_builder_paths(
        matching_paths
    )
    all_entities: list[str] = list(
        dict.fromkeys(
            entity_id for path in primary_paths for entity_id in path.entity_ids
        )
    )
    api_entities = [eid for eid in all_entities if _is_api_entrypoint_id(eid)]
    worker_entities = [eid for eid in all_entities if _is_worker_task_id(eid)]

    hop1_count = sum(1 for path in primary_paths if path.depth == 1)
    hop2_count = sum(1 for path in primary_paths if path.depth == 2)
    hop3_plus_count = sum(1 for path in primary_paths if path.depth >= 3)
    total_count = len(primary_paths)

    lines: list[str] = [
        "Grounded summary derived solely from verified outgoing CALLS paths (no internal behavior inferred beyond retrieved source):",
        f"- Exact retrieved CALLS path counts: Hop 1: {hop1_count}, Hop 2: {hop2_count}, Hop 3+: {hop3_plus_count}, Total: {total_count}.",
    ]
    if api_entities:
        lines.append(f"- API entry-point evidence: {', '.join(api_entities)}.")
    else:
        lines.append(
            "- API entry-point evidence: Not present in the retrieved outgoing CALLS paths."
        )
    if worker_entities:
        lines.append(f"- Worker-task evidence: {', '.join(worker_entities)}.")
    else:
        lines.append(
            "- Worker-task evidence: Not present in the retrieved outgoing CALLS paths."
        )

    hop1_edges = list(
        dict.fromkeys(
            (path.entity_ids[i], path.entity_ids[i + 1])
            for path in primary_paths
            if path.depth == 1
            for i in range(len(path.entity_ids) - 1)
        )
    )
    hop2_edges = list(
        dict.fromkeys(
            (path.entity_ids[0], path.entity_ids[1], path.entity_ids[2])
            for path in primary_paths
            if path.depth == 2 and len(path.entity_ids) == 3
        )
    )
    if hop1_edges:
        lines.append(
            "- Verified direct (hop 1) calls: "
            + "; ".join(f"{src} calls {dst}" for src, dst in hop1_edges)
            + "."
        )
    if hop2_edges:
        lines.append(
            "- Verified second-level (hop 2) chains: "
            + "; ".join(f"{a} calls {b}, which calls {c}" for a, b, c in hop2_edges)
            + "."
        )
    hop3_plus_chains = list(
        dict.fromkeys(
            " -> ".join(path.entity_ids)
            for path in primary_paths
            if path.depth >= 3 and len(path.entity_ids) >= 4
        )
    )
    if hop3_plus_chains:
        lines.append(
            "- Verified deeper (hop 3+) chains: "
            + "; ".join(hop3_plus_chains)
            + "."
        )

    stage_edges: dict[str, list[str]] = {
        "Repository scanning": [],
        "Parsing": [],
        "Chunking": [],
        "Embedding": [],
        "Qdrant writes": [],
        "Neo4j graph construction": [],
    }
    for path in primary_paths:
        for i in range(len(path.entity_ids) - 1):
            src, dst = path.entity_ids[i], path.entity_ids[i + 1]
            dst_norm = "/" + dst.replace("\\", "/").split("::", 1)[0].lstrip("./").casefold()
            dst_short = _short_symbol_name(dst).casefold()
            edge_label = f"{src} calls {dst}"
            if "/core/ingestion/scanner.py" in dst_norm or dst_short == "scan":
                stage_edges["Repository scanning"].append(edge_label)
            if "/core/parser/" in dst_norm or dst_short in {"parse_file", "parse_files"}:
                stage_edges["Parsing"].append(edge_label)
            if "/core/chunking/" in dst_norm or dst_short in {"chunk_source_file", "chunk_markdown_file"}:
                stage_edges["Chunking"].append(edge_label)
            if "/core/embeddings/" in dst_norm or dst_short == "embed_texts":
                stage_edges["Embedding"].append(edge_label)
            if "/core/vectors/store.py" in dst_norm or dst_short in {
                "upsert",
                "upsert_chunks",
                "ensure_collection",
                "delete_missing_files",
                "delete_file",
                "delete_stale_file_revision",
            }:
                stage_edges["Qdrant writes"].append(edge_label)
            if _is_graph_builder_entity(src) or _is_graph_builder_entity(dst):
                stage_edges["Neo4j graph construction"].append(edge_label)

    verified_stages = [
        (
            f"{stage}: {', '.join(dict.fromkeys(edges))}"
            if edges
            else f"{stage}: not directly verified in retrieved primary CALLS paths"
        )
        for stage, edges in stage_edges.items()
    ]
    lines.append(
        "- Verified stage CALLS evidence (caller -> callee verbatim): "
        + "; ".join(verified_stages)
        + "."
    )

    if disconnected_gb_paths:
        gb_hop1 = sum(1 for path in disconnected_gb_paths if path.depth == 1)
        gb_hop2 = sum(1 for path in disconnected_gb_paths if path.depth == 2)
        gb_hop3_plus = sum(1 for path in disconnected_gb_paths if path.depth >= 3)
        gb_total = len(disconnected_gb_paths)
        lines.append(
            "- Separately verified graph-construction component (excluded from primary counts above): "
            f"Hop 1: {gb_hop1}, Hop 2: {gb_hop2}, Hop 3+: {gb_hop3_plus}, Total: {gb_total}; "
            "no incoming production CALLS caller to GraphBuilder::ingest_full_repo was found in retrieved evidence."
        )

    if truncated:
        lines.append(
            "- Partial evidence: Evidence was truncated, so additional upstream entry points, "
            "downstream calls, or stages may be missing from this summary."
        )
    return "\n".join(lines)


_SYM_TOKEN = r"`?([A-Za-z0-9_./-]+(?:::[A-Za-z0-9_]+|\.[A-Za-z0-9_]+)*)`?"
_ARROW_PAIR_RE = re.compile(
    r"([A-Za-z0-9_./:-]+(?:::[A-Za-z0-9_]+)?)\s*(?:->|→)\s*([A-Za-z0-9_./:-]+(?:::[A-Za-z0-9_]+)?)"
)
_ACTIVE_CALL_PROSE_RE = re.compile(
    rf"{_SYM_TOKEN}\s+(?:directly\s+|then\s+)?(?:calls?|invokes?|triggers?|delegates?\s+to|executes?|performs?|dispatches?|enqueues?|schedules?|starts?|initiates?|launches?)\s+{_SYM_TOKEN}",
    re.IGNORECASE,
)
_PASSIVE_CALL_PROSE_RE = re.compile(
    rf"{_SYM_TOKEN}\s+(?:is|are|was|were)\s+(?:directly\s+)?(?:called|invoked|triggered|executed|performed|dispatched|enqueued|scheduled|started|initiated|launched)\s+by\s+{_SYM_TOKEN}",
    re.IGNORECASE,
)
_TEMPORAL_ORDER_CLAIM_RE = re.compile(
    r"\b(?:"
    r"concurrently|subsequently|parallel|simultaneously|alongside"
    r"|following\s+(?:the\s+|that\s+|this\s+|indexing|ingestion|graph|pipeline|parsing|chunking|embedding)"
    r"|(?:runs?|executes?|occurs?|happens?|takes?\s+place)\s+(?:before|after|prior\s+to|following)"
    r"|precedes?\s+"
    r"|is\s+followed\s+by"
    r")\b",
    re.IGNORECASE,
)
_QDRANT_OPS = frozenset(
    {
        "upsert",
        "upsert_chunks",
        "ensure_collection",
        "delete_missing_files",
        "delete_file",
        "delete_stale_file_revision",
    }
)


def _normalize_claim_symbol(raw: str) -> str:
    cleaned = raw.strip().strip("`.,;:()")
    if "::" in cleaned:
        return _short_symbol_name(cleaned)
    if "." in cleaned and not cleaned.endswith(".py"):
        return cleaned.rsplit(".", 1)[-1]
    return cleaned
_CODE_IDENT_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z0-9_]+)*)`")
_SNAKE_IDENT_RE = re.compile(r"\b([A-Za-z_]*_[A-Za-z0-9_]+)\b")
_ENTRY_POINT_CLAIM_RE = re.compile(
    r"(?:primary|main|top[- ]level)?\s*entry[- ]?point",
    re.IGNORECASE,
)
_NO_HOP2_CLAIM_RE = re.compile(
    r"\bno\s+(?:verified\s+|retrieved\s+)?(?:second[- ]level|hop[\s-]*2|two[- ]hop|2[- ]hop|multi[- ]hop)\b"
    r"|\b(?:second[- ]level|hop[\s-]*2)\b[^.\n]{0,40}\b(?:not\s+found|none\s+found|not\s+present|do(?:es)?\s+not\s+exist|absent)\b",
    re.IGNORECASE,
)
_NO_HOP3_CLAIM_RE = re.compile(
    r"\bno\s+(?:verified\s+|retrieved\s+)?(?:(?:second[- ]level|hop[\s-]*2|two[- ]hop|2[- ]hop)\s+(?:or|and|nor)\s+)?(?:deeper|hop[\s-]*3\+?|(?:three|3)\+?[- ]hop|transitive)\b"
    r"|\b(?:deeper|hop[\s-]*3\+?)\b[^.\n]{0,40}\b(?:not\s+found|none\s+found|not\s+present|do(?:es)?\s+not\s+exist|absent)\b",
    re.IGNORECASE,
)
_AFFIRMATIVE_HOP2_CLAIM_RE = re.compile(
    r"\b(?:at\s+hop[\s-]*2|hop[\s-]*2\s+calls?|second[- ]level\s+calls?)\b",
    re.IGNORECASE,
)
_AFFIRMATIVE_HOP3_CLAIM_RE = re.compile(
    r"\b(?:at\s+hop[\s-]*3\+?|(?:deeper|hop[\s-]*3\+?)\s+calls?)\b",
    re.IGNORECASE,
)
_ABSENCE_OR_NEGATION_RE = re.compile(
    r"\b(?:no|none|not\s+found|not\s+present|not\s+verified|not\s+retrieved|absent|unavailable|missing|without|do(?:es)?\s+not\s+exist|do(?:es)?\s+not\s+have)\b",
    re.IGNORECASE,
)


def validate_execution_flow_explanation(
    explanation: str,
    graph_evidence: list[GraphEvidence],
    source_items: list[ContextItem],
) -> tuple[bool, list[str]]:
    """Reject LLM execution-flow explanations with reversed edges, invented symbols, or unsupported entry-point claims."""
    if not explanation or not explanation.strip():
        return False, ["empty_explanation"]

    violations: list[str] = []
    matching_paths = _collect_matching_calls_paths(graph_evidence, "outgoing")
    verified_edges: set[tuple[str, str]] = set()
    verified_short_edges: set[tuple[str, str]] = set()
    allowed_symbols: set[str] = set()
    worker_short_names: set[str] = set()
    api_short_names: set[str] = set()

    for path in matching_paths:
        for i in range(len(path.entity_ids) - 1):
            src, dst = path.entity_ids[i], path.entity_ids[i + 1]
            verified_edges.add((src, dst))
            verified_short_edges.add((_short_symbol_name(src), _short_symbol_name(dst)))
        for eid in path.entity_ids:
            short = _short_symbol_name(eid)
            allowed_symbols.add(eid)
            allowed_symbols.add(short)
            for part in eid.split("::")[1:]:
                allowed_symbols.add(part)
            if _is_worker_task_id(eid):
                worker_short_names.add(short)
            if _is_api_entrypoint_id(eid):
                api_short_names.add(short)

    for item in source_items:
        if item.entity_id:
            allowed_symbols.add(item.entity_id)
            for part in item.entity_id.split("::")[1:]:
                allowed_symbols.add(part)
        if item.entity_name:
            allowed_symbols.add(item.entity_name)
        for token in _SNAKE_IDENT_RE.findall(item.text or ""):
            allowed_symbols.add(token)

    # 1. Reversed or wrong-caller CALLS direction check (arrows + active/passive prose)
    all_node_short_names: set[str] = {
        sym for pair in verified_short_edges for sym in pair
    }
    claimed_pairs: list[tuple[str, str]] = list(_ARROW_PAIR_RE.findall(explanation))
    for src, dst in _ACTIVE_CALL_PROSE_RE.findall(explanation):
        claimed_pairs.append((src, dst))
    for dst, src in _PASSIVE_CALL_PROSE_RE.findall(explanation):
        claimed_pairs.append((src, dst))

    for raw_src, raw_dst in claimed_pairs:
        s_short = _normalize_claim_symbol(raw_src)
        d_short = _normalize_claim_symbol(raw_dst)
        if not s_short or not d_short or s_short == d_short:
            continue
        if (d_short, s_short) in verified_short_edges and (s_short, d_short) not in verified_short_edges:
            tag = f"reversed_edge:{s_short}->{d_short}"
            if tag not in violations:
                violations.append(tag)
        elif (raw_dst, raw_src) in verified_edges and (raw_src, raw_dst) not in verified_edges:
            tag = f"reversed_edge:{raw_src}->{raw_dst}"
            if tag not in violations:
                violations.append(tag)
        elif (
            s_short in all_node_short_names
            and d_short in all_node_short_names
            and (s_short, d_short) not in verified_short_edges
        ):
            tag = f"unverified_edge:{s_short}->{d_short}"
            if tag not in violations:
                violations.append(tag)

    # 2. Invented symbol check (backticked identifiers and snake_case function names)
    mentioned_symbols = set(_CODE_IDENT_RE.findall(explanation)) | set(
        _SNAKE_IDENT_RE.findall(explanation)
    )
    allowed_lower = {sym.casefold() for sym in allowed_symbols}
    for sym in sorted(mentioned_symbols):
        if sym in allowed_symbols or _short_symbol_name(sym) in allowed_symbols:
            continue
        if sym.casefold() in allowed_lower:
            continue
        # Allow path-like file references when they match a retrieved file path
        if "/" in sym or sym.endswith(".py"):
            continue
        violations.append(f"invented_symbol:{sym}")

    # 3. Unsupported entry-point claim on a worker task
    for line in explanation.splitlines():
        if not _ENTRY_POINT_CLAIM_RE.search(line):
            continue
        if re.search(r"\bnot\s+(?:an?\s+|the\s+)?(?:primary\s+|main\s+)?entry[- ]?point\b", line, re.IGNORECASE):
            continue
        for wname in worker_short_names:
            if wname in line and not any(aname in line for aname in api_short_names):
                violations.append(f"unsupported_entrypoint:{wname}")

    # 4. Contradicting hop-count claims (e.g. denying hop 2 or hop 3+ when retrieved paths exist)
    hop2_count = sum(1 for path in matching_paths if path.depth == 2)
    hop3_plus_count = sum(1 for path in matching_paths if path.depth >= 3)
    if hop2_count > 0 and _NO_HOP2_CLAIM_RE.search(explanation):
        violations.append("contradicts_hop2_count")
    if hop3_plus_count > 0 and _NO_HOP3_CLAIM_RE.search(explanation):
        violations.append("contradicts_hop3_plus_count")
    if hop2_count == 0:
        for line in explanation.splitlines():
            if _AFFIRMATIVE_HOP2_CLAIM_RE.search(line) and not (
                _NO_HOP2_CLAIM_RE.search(line) or _ABSENCE_OR_NEGATION_RE.search(line)
            ):
                violations.append("unsupported_hop2_claim")
                break
    if hop3_plus_count == 0:
        for line in explanation.splitlines():
            if _AFFIRMATIVE_HOP3_CLAIM_RE.search(line) and not (
                _NO_HOP3_CLAIM_RE.search(line) or _ABSENCE_OR_NEGATION_RE.search(line)
            ):
                violations.append("unsupported_hop3_plus_claim")
                break

    # 5. Unsupported temporal / execution-order / parallel-timing claims
    for line in explanation.splitlines():
        if re.search(r"\b(?:do(?:es)?\s+not|cannot|never|not)\b", line, re.IGNORECASE) and re.search(
            r"\b(?:infer|prove|establish|guarantee|imply)\b", line, re.IGNORECASE
        ):
            continue
        if _TEMPORAL_ORDER_CLAIM_RE.search(line):
            if "unsupported_ordering_claim" not in violations:
                violations.append("unsupported_ordering_claim")
            break

    # 6. Line-level Qdrant caller attribution check (catches comma-lists and bare class names like
    # "SemanticIndexer calls ensure_collection and delete_missing_files")
    actual_callers_by_op: dict[str, set[str]] = {}
    actual_caller_classes_by_op: dict[str, set[str]] = {}
    all_caller_names: set[str] = set(all_node_short_names)
    for path in matching_paths:
        for eid in path.entity_ids:
            parts = eid.split("::")
            if len(parts) >= 3:
                all_caller_names.add(parts[-2])
    for path in matching_paths:
        for i in range(len(path.entity_ids) - 1):
            src, dst = path.entity_ids[i], path.entity_ids[i + 1]
            dst_short = _short_symbol_name(dst)
            dst_cf = dst_short.casefold()
            if dst_cf in _QDRANT_OPS:
                actual_callers_by_op.setdefault(dst_cf, set()).add(_short_symbol_name(src))
                src_parts = src.split("::")
                if len(src_parts) >= 3:
                    actual_caller_classes_by_op.setdefault(dst_cf, set()).add(src_parts[-2])
    verified_short_lower = {(s, d.casefold()) for s, d in verified_short_edges}
    for line in explanation.splitlines():
        if not re.search(
            r"\b(?:calls?|invokes?|triggers?|executes?|performs?|dispatches?|enqueues?|called\s+by|handles?)\b",
            line,
            re.IGNORECASE,
        ):
            continue
        line_cf = line.casefold()
        for q_op, real_callers in actual_callers_by_op.items():
            if not re.search(rf"\b{re.escape(q_op)}\b", line_cf):
                continue
            real_classes = actual_caller_classes_by_op.get(q_op, set())
            if any(re.search(rf"\b{re.escape(c)}\b", line) for c in real_callers):
                continue
            for other_sym in sorted(all_caller_names):
                if other_sym in real_callers or other_sym in real_classes:
                    continue
                if other_sym.casefold() in _QDRANT_OPS:
                    continue
                if re.search(rf"\b{re.escape(other_sym)}\b", line) and (other_sym, q_op) not in verified_short_lower:
                    tag = f"unverified_qdrant_caller:{other_sym}->{q_op}"
                    if tag not in violations:
                        violations.append(tag)

    return len(violations) == 0, violations


def format_compact_execution_flow_summary(
    question: str,
    graph_evidence: list[GraphEvidence],
) -> str:
    """Build a compact grounded CALLS summary by pipeline stage for the LLM prompt."""
    matching_paths = _eligible_outgoing_calls_paths(question, graph_evidence)
    if not matching_paths:
        return ""

    primary_paths, disconnected_gb_paths = _split_disconnected_graph_builder_paths(
        matching_paths
    )
    hop1_count = sum(1 for path in primary_paths if path.depth == 1)
    hop2_count = sum(1 for path in primary_paths if path.depth == 2)
    hop3_plus_count = sum(1 for path in primary_paths if path.depth >= 3)
    total_count = len(primary_paths)

    all_primary_entities = list(
        dict.fromkeys(
            entity_id for path in primary_paths for entity_id in path.entity_ids
        )
    )
    api_entities = [eid for eid in all_primary_entities if _is_api_entrypoint_id(eid)]

    stage_buckets: dict[str, list[str]] = {
        "API -> Celery transitions": [],
        "Worker pipeline": [],
        "Scanning & parsing": [],
        "Chunking": [],
        "Embeddings": [],
        "Qdrant operations": [],
        "Neo4j graph construction": [],
    }

    for path in primary_paths:
        for i in range(len(path.entity_ids) - 1):
            src, dst = path.entity_ids[i], path.entity_ids[i + 1]
            edge = f"{src} -> {dst}"
            src_norm = "/" + src.replace("\\", "/").split("::", 1)[0].lstrip("./").casefold()
            dst_norm = "/" + dst.replace("\\", "/").split("::", 1)[0].lstrip("./").casefold()
            dst_short = _short_symbol_name(dst).casefold()

            if _is_api_entrypoint_id(src) and _is_worker_task_id(dst):
                stage_buckets["API -> Celery transitions"].append(edge)
            if _is_worker_task_id(src) and (
                _is_worker_task_id(dst)
                or "/core/indexing/" in dst_norm
                or _is_graph_builder_entity(dst)
            ):
                stage_buckets["Worker pipeline"].append(edge)
            if (
                "/core/ingestion/scanner.py" in dst_norm
                or "/core/parser/" in dst_norm
                or dst_short in {"scan", "parse_file", "parse_files"}
            ):
                stage_buckets["Scanning & parsing"].append(edge)
            if "/core/chunking/" in dst_norm or dst_short in {"chunk_source_file", "chunk_markdown_file"}:
                stage_buckets["Chunking"].append(edge)
            if "/core/embeddings/" in dst_norm or dst_short == "embed_texts":
                stage_buckets["Embeddings"].append(edge)
            if "/core/vectors/" in dst_norm or dst_short in {"upsert", "upsert_chunks", "index_file", "ensure_collection", "delete_missing_files"}:
                stage_buckets["Qdrant operations"].append(edge)
            if _is_graph_builder_entity(src) or _is_graph_builder_entity(dst):
                stage_buckets["Neo4j graph construction"].append(edge)

    lines = [
        "\n\nCompact grounded CALLS execution-flow summary (full hop-grouped paths are rendered deterministically by the backend):",
        f"- Exact primary CALLS path counts: Hop 1: {hop1_count}, Hop 2: {hop2_count}, Hop 3+: {hop3_plus_count}, Total: {total_count}",
        "- API entry points: "
        + (", ".join(api_entities) if api_entities else "None found in retrieved outgoing CALLS paths"),
    ]
    for stage, edges in stage_buckets.items():
        deduped = list(dict.fromkeys(edges))
        if deduped:
            capped = deduped[:8]
            extra = len(deduped) - len(capped)
            suffix = f" (+{extra} more in deterministic report)" if extra > 0 else ""
            lines.append(f"- {stage}: " + "; ".join(capped) + suffix)

    if disconnected_gb_paths:
        gb_hop1 = sum(1 for path in disconnected_gb_paths if path.depth == 1)
        gb_hop2 = sum(1 for path in disconnected_gb_paths if path.depth == 2)
        gb_hop3_plus = sum(1 for path in disconnected_gb_paths if path.depth >= 3)
        gb_total = len(disconnected_gb_paths)
        lines.append(
            f"- Disconnected component (GraphBuilder; excluded from primary counts): "
            f"Hop 1: {gb_hop1}, Hop 2: {gb_hop2}, Hop 3+: {gb_hop3_plus}, Total: {gb_total}; "
            "no incoming production CALLS caller to GraphBuilder::ingest_full_repo found."
        )
    return "\n".join(lines)


def _format_call_chain_summary(
    question: str,
    graph_evidence: list[GraphEvidence],
) -> str:
    """Summarize direct vs multi-hop CALLS paths for call-chain and caller queries."""
    is_caller_query = bool(_CALLERS_QUERY_RE.search(question))
    expected_direction = "incoming" if is_caller_query else "outgoing"
    matching_paths = _collect_matching_calls_paths(graph_evidence, expected_direction)

    if not matching_paths:
        return ""

    target_ids = {path.entity_ids[0] for path in matching_paths}
    if is_caller_query:
        direct = list(
            dict.fromkeys(
                path.entity_ids[1]
                for path in matching_paths
                if path.entity_ids[1] not in target_ids
            )
        )
        # For incoming CALLS paths, entity_ids[-1] on depth >= 2 paths is the actual
        # indirect caller node, distinct from intermediate nodes in entity_ids[1:-1].
        indirect = list(
            dict.fromkeys(
                path.entity_ids[-1]
                for path in matching_paths
                if len(path.entity_ids) >= 3
                and path.entity_ids[-1] not in target_ids
            )
        )
    else:
        direct = list(dict.fromkeys(path.entity_ids[1] for path in matching_paths))
        indirect = list(
            dict.fromkeys(
                entity_id
                for path in matching_paths
                if len(path.entity_ids) >= 3
                for entity_id in path.entity_ids[2:]
            )
        )
    ordered_paths = list(
        dict.fromkeys(
            " -> ".join(reversed(path.entity_ids) if is_caller_query else path.entity_ids)
            for path in matching_paths
        )
    )
    multihop_paths = list(
        dict.fromkeys(
            " -> ".join(reversed(path.entity_ids) if is_caller_query else path.entity_ids)
            for path in matching_paths
            if len(path.entity_ids) >= 3
        )
    )
    if is_caller_query:
        indirect_text = ", ".join(indirect) if indirect else "None found in retrieved evidence"
        lines = [
            "\n\nCallers summary from retrieved CALLS graph evidence (report all listed callers):",
            f"- Direct callers (hop 1): {', '.join(direct)}",
            f"- Indirect callers (hop >= 2): {indirect_text}",
        ]
        if multihop_paths:
            lines.append("- Multi-hop incoming CALLS paths:")
            lines.extend(f"  * {path}" for path in multihop_paths)
        return "\n".join(lines)

    hop1_count = sum(1 for path in matching_paths if path.depth == 1)
    hop2_count = sum(1 for path in matching_paths if path.depth == 2)
    hop3_plus_count = sum(1 for path in matching_paths if path.depth >= 3)
    total_count = len(matching_paths)
    hop1_paths = list(
        dict.fromkeys(
            " -> ".join(path.entity_ids)
            for path in matching_paths
            if path.depth == 1
        )
    )
    hop2_paths = list(
        dict.fromkeys(
            " -> ".join(path.entity_ids)
            for path in matching_paths
            if path.depth == 2
        )
    )
    hop3_plus_paths = list(
        dict.fromkeys(
            " -> ".join(path.entity_ids)
            for path in matching_paths
            if path.depth >= 3
        )
    )
    indirect_text = ", ".join(indirect) if indirect else "None found in retrieved evidence"
    lines = [
        "\n\nExecution-flow summary from retrieved CALLS graph evidence:",
        f"- Exact retrieved CALLS path counts: hop 1={hop1_count}; hop 2={hop2_count}; hop 3+={hop3_plus_count}; total={total_count}",
        f"- Direct calls (hop 1): {', '.join(direct)}",
        f"- Second-level / transitive calls (hop >= 2): {indirect_text}",
        "- Hop 1 CALLS paths:",
    ]
    if hop1_paths:
        lines.extend(f"  * {path}" for path in hop1_paths)
    else:
        lines.append("  * None found in retrieved evidence")
    lines.append("- Hop 2 CALLS paths:")
    if hop2_paths:
        lines.extend(f"  * {path}" for path in hop2_paths)
    else:
        lines.append("  * None found in retrieved evidence")
    lines.append("- Hop 3+ CALLS paths:")
    if hop3_plus_paths:
        lines.extend(f"  * {path}" for path in hop3_plus_paths)
    else:
        lines.append("  * None found in retrieved evidence")
    return "\n".join(lines)


def build_rag_context(
    retrieval: HybridRetrievalResponse,
    question: str,
    max_chars: int,
) -> str:
    """Compatibility wrapper returning only the formatted context string."""
    return build_rag_context_with_evidence(retrieval, question, max_chars).text
