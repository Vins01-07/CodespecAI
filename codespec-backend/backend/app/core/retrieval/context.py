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


def format_execution_flow_report(
    question: str,
    graph_evidence: list[GraphEvidence],
    *,
    truncated: bool = False,
) -> str:
    """Format exact outgoing CALLS counts and hop-grouped paths deterministically."""
    if not is_call_chain_query(question) or _CALLERS_QUERY_RE.search(question):
        return ""
    matching_paths = _collect_matching_calls_paths(graph_evidence, "outgoing")
    if not matching_paths:
        return ""

    hop1_count = sum(1 for path in matching_paths if path.depth == 1)
    hop2_count = sum(1 for path in matching_paths if path.depth == 2)
    hop3_plus_count = sum(1 for path in matching_paths if path.depth >= 3)
    total_count = len(matching_paths)

    def _group_paths(predicate) -> list[str]:
        return list(
            dict.fromkeys(
                " -> ".join(path.entity_ids)
                for path in matching_paths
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

    if truncated:
        lines.extend([
            "",
            "Note: Evidence was truncated to fit context limits; the counts and path listing above are partial.",
        ])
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
