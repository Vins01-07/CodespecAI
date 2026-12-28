from __future__ import annotations

import re
from typing import Any, Iterable

from app.models.retrieval import GraphEvidence, HybridRetrievalResponse

_README_INSTRUCTION_PATTERNS = (
    re.compile(
        r"\b(?:do\s+not|don['’]?t|never)\s+"
        r"(?:use|include|read|consult|reference|rely\s+on)\b[\s\S]{0,40}\breadme\b",
        re.I,
    ),
    re.compile(r"\b(?:avoid|exclude|ignore)\b[\s\S]{0,40}\breadme\b", re.I),
    re.compile(r"\bwithout\s+(?:using\s+)?(?:the\s+)?readme\b", re.I),
)

_CALL_CHAIN_PATTERNS = (
    re.compile(r"->"),
    re.compile(
        r"\b(?:call\s*chain|call\s*graph|call\s*flow|execution\s*(?:path|flow|trace)|"
        r"trace\b|walk\s+through|step\s+by\s+step|what\s+does\b[\s\S]{0,40}\bcall\b|"
        r"how\s+does\b[\s\S]{0,60}\b(?:call|reach)\b|"
        r"intermediate\s+(?:function|method|class|step|file|node)s?\b|"
        r"calls?\b[\s\S]{0,30}\b(?:chain|flow|sequence)\b)",
        re.I,
    ),
)

_CALLERS_QUERY_RE = re.compile(
    r"\b(?:"
    r"(?:who|what)\s+(?!does\b|do\b|did\b)(?:[\w-]+\s+){0,4}calls?"
    r"|callers?\s+of"
    r"|called\s+by"
    r"|dependents?\s+of"
    r"|(?:affected|impacted)\s+by"
    r"|impact\s+of\s+changing"
    r"|blast\s+radius"
    r"|(?:what|which)(?!\s+(?:does|do|did)\b)\s+(?:[\w-]+\s+){0,4}"
    r"(?:depends?\s+on|uses?|imports?|references?|will\s+break|would\s+break|breaks?\s+if"
    r"|(?:is|are|will\s+be|would\s+be)\s+(?:affected|impacted))"
    r"|if\b[\s\S]{1,60}\b(?:changes?|changed|modif(?:y|ied)|remov(?:e|ed)|renam(?:e|ed)|refactor(?:ed)?)\b"
    r"[\s\S]{0,80}\b(?:affected|impacted|break(?:s)?|broken|depend(?:s|ent|ents)?|callers?)\b"
    r")\b",
    re.I,
)


def is_call_chain_query(query: str) -> bool:
    """Return whether the query asks about function call chains or execution flow."""
    return any(pattern.search(query) for pattern in _CALL_CHAIN_PATTERNS) or bool(
        _CALLERS_QUERY_RE.search(query)
    )


def readme_exclusion_requested(query: str) -> bool:
    """Return whether the user explicitly asks to omit README files."""
    return any(pattern.search(query) for pattern in _README_INSTRUCTION_PATTERNS)


def is_readme_path(path: str | None) -> bool:
    """Recognize README files regardless of path separator or extension."""
    if not path:
        return False
    normalized = str(path).replace("\\", "/").split("::", 1)[0].rstrip("/")
    basename = normalized.rsplit("/", 1)[-1].casefold()
    return bool(re.fullmatch(r"readme(?:\..+)?", basename))


def _readme_evidence_path(evidence: GraphEvidence) -> str | None:
    return evidence.file_path or evidence.entity_id


def _is_calls_path(item: GraphEvidence) -> bool:
    return bool(item.path.relationships) and all(rel == "CALLS" for rel in item.path.relationships)


def _is_imports_only_path(item: GraphEvidence) -> bool:
    return bool(item.path.relationships) and all(rel == "IMPORTS" for rel in item.path.relationships)


def filter_graph_evidence(
    evidence: Iterable[GraphEvidence],
    query: str,
) -> list[GraphEvidence]:
    items = list(evidence)
    if readme_exclusion_requested(query):
        items = [
            item
            for item in items
            if not is_readme_path(_readme_evidence_path(item))
            and not any(is_readme_path(entity_id) for entity_id in item.path.entity_ids)
        ]

    # Deduplicate identical graph paths while preserving priority order.
    deduped: list[GraphEvidence] = []
    seen_paths: set[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = set()
    for item in items:
        path_key = (
            tuple(item.path.entity_ids),
            tuple(item.path.relationships),
            tuple(item.path.directions),
        )
        if path_key in seen_paths:
            continue
        seen_paths.add(path_key)
        deduped.append(item)
    items = deduped

    if is_call_chain_query(query):
        calls_only = [item for item in items if _is_calls_path(item)]
        if calls_only:
            items = calls_only
            if _CALLERS_QUERY_RE.search(query):
                incoming_only = [
                    item
                    for item in items
                    if item.path.directions
                    and all(direction == "incoming" for direction in item.path.directions)
                ]
                items = incoming_only
            else:
                outgoing_only = [
                    item
                    for item in items
                    if item.path.directions
                    and all(direction == "outgoing" for direction in item.path.directions)
                ]
                if outgoing_only:
                    items = outgoing_only
    else:
        has_calls = any(_is_calls_path(item) for item in items)
        if has_calls:
            non_imports = [item for item in items if not _is_imports_only_path(item)]
            if non_imports:
                items = non_imports

    return items


def filter_readme_evidence(
    response: HybridRetrievalResponse,
    query: str,
) -> HybridRetrievalResponse:
    """Filter README chunks and graph evidence only when explicitly requested."""
    if not readme_exclusion_requested(query):
        return response
    return response.model_copy(
        update={
            "items": [item for item in response.items if not is_readme_path(item.file_path)],
            "graph_evidence": filter_graph_evidence(response.graph_evidence, query),
        }
    )


def filter_readme_hits(hits: Iterable[Any], query: str) -> list[Any]:
    """Filter vector hits using their file_path payload while preserving order."""
    if not readme_exclusion_requested(query):
        return list(hits)
    return [
        hit
        for hit in hits
        if not is_readme_path((getattr(hit, "payload", None) or {}).get("file_path"))
    ]
