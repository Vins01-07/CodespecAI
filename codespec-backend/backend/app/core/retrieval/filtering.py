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


def filter_graph_evidence(
    evidence: Iterable[GraphEvidence],
    query: str,
) -> list[GraphEvidence]:
    if not readme_exclusion_requested(query):
        return list(evidence)
    return [
        item
        for item in evidence
        if not is_readme_path(_readme_evidence_path(item))
        and not any(is_readme_path(entity_id) for entity_id in item.path.entity_ids)
    ]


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
