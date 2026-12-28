from __future__ import annotations

from dataclasses import dataclass

from app.core.retrieval.filtering import (
    _CALLERS_QUERY_RE,
    _is_calls_path,
    filter_readme_evidence,
    is_call_chain_query,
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
        call_chain_summary = _fit_call_chain_summary(
            question, eligible_graph_evidence, remaining
        )
    reserved_summary_chars = len(call_chain_summary)
    remaining -= reserved_summary_chars

    if eligible_items and remaining:
        heading = "\n\nRetrieved source code (indexed evidence):"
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
    if eligible_graph_evidence and remaining:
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
            break
        sections.append(line)
        remaining -= len(line)
        included_graph_evidence.append(evidence)

    summary_appended = False
    if call_chain_summary:
        remaining += reserved_summary_chars
        if len(call_chain_summary) <= remaining:
            sections.append(call_chain_summary)
            remaining -= len(call_chain_summary)
            summary_appended = True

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
    trimmed = list(graph_evidence)
    while trimmed:
        summary = _format_call_chain_summary(question, trimmed)
        if not summary:
            return ""
        if len(summary) <= max_summary_chars:
            return summary
        trimmed.pop()
    return ""


def _format_call_chain_summary(
    question: str,
    graph_evidence: list[GraphEvidence],
) -> str:
    """Summarize direct vs multi-hop CALLS paths for call-chain and caller queries."""
    is_caller_query = bool(_CALLERS_QUERY_RE.search(question))
    expected_direction = "incoming" if is_caller_query else "outgoing"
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

    indirect_text = ", ".join(indirect) if indirect else "None found in retrieved evidence"
    lines = [
        "\n\nExecution-flow summary from retrieved CALLS graph evidence (report hop-1 and hop-2+ paths in order):",
        f"- Direct calls (hop 1): {', '.join(direct)}",
        f"- Second-level / transitive calls (hop >= 2): {indirect_text}",
        "- Outgoing CALLS paths in traversal order:",
    ]
    lines.extend(f"  * {path}" for path in ordered_paths)
    return "\n".join(lines)


def build_rag_context(
    retrieval: HybridRetrievalResponse,
    question: str,
    max_chars: int,
) -> str:
    """Compatibility wrapper returning only the formatted context string."""
    return build_rag_context_with_evidence(retrieval, question, max_chars).text
