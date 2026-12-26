from __future__ import annotations

from dataclasses import dataclass

from app.core.retrieval.filtering import filter_readme_evidence
from app.models.retrieval import ContextItem, GraphEvidence, HybridRetrievalResponse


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
    included_items: list[ContextItem] = []
    included_graph_evidence: list[GraphEvidence] = []
    seen_items: set[tuple[str, str, int, int]] = set()
    eligible_items = [
        item for item in retrieval.items if item.file_path.strip() and item.text.strip()
    ]
    eligible_graph_evidence = [
        evidence for evidence in retrieval.graph_evidence if evidence.file_path
    ]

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
        if evidence.line_start is not None:
            location += f":{evidence.line_start}-{evidence.line_end or evidence.line_start}"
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

    if not included_items and not included_graph_evidence and remaining:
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


def build_rag_context(
    retrieval: HybridRetrievalResponse,
    question: str,
    max_chars: int,
) -> str:
    """Compatibility wrapper returning only the formatted context string."""
    return build_rag_context_with_evidence(retrieval, question, max_chars).text
