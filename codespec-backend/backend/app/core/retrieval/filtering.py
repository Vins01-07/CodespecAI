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
        r"\b(?:call[\s_-]*chain|call[\s_-]*graph|call[\s_-]*flow|"
        r"execution[\s_-]*(?:path|flow|trace|sequence)|"
        r"(?:indexing|ingestion|pipeline)[\s_-]+flow|"
        r"trace\b|walk\s+through|step\s+by\s+step|what\s+does\b[\s\S]{0,40}\bcall\b|"
        r"how\s+does\b[\s\S]{0,60}\b(?:call|reach)\b|"
        r"intermediate\s+(?:function|method|class|step|file|node)s?\b|"
        r"calls?\b[\s\S]{0,30}\b(?:chain|flow|sequence)\b|"
        r"end[\s_-]*to[\s_-]*end\b)",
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


_NON_PRODUCTION_REQUEST_RE = re.compile(
    r"\b(?:in|from|about|include|including|with|show|explain)\s+(?:the\s+)?"
    r"(?:tests?|pytest|unittest|fixtures?|examples?|demos?|samples?|readme|docs?|documentation|markdown)\b",
    re.I,
)

_NON_PRODUCTION_DIR_SEGMENTS = frozenset(
    {
        "test",
        "tests",
        "__tests__",
        "spec",
        "specs",
        "fixture",
        "fixtures",
        "__fixtures__",
        "testdata",
        "example",
        "examples",
        "demo",
        "demos",
        "sample",
        "samples",
        "doc",
        "docs",
        "documentation",
    }
)

_NON_PRODUCTION_EXTENSIONS = (".md", ".rst", ".adoc", ".txt")


def is_non_production_path(path: str | None) -> bool:
    """Recognize tests, fixtures, examples, and documentation files."""
    if not path:
        return False
    normalized = str(path).replace("\\", "/").split("::", 1)[0].strip().lstrip("./")
    if not normalized:
        return False
    if is_readme_path(normalized):
        return True
    parts = [part.casefold() for part in normalized.split("/") if part]
    if not parts:
        return False
    if any(segment in _NON_PRODUCTION_DIR_SEGMENTS for segment in parts[:-1]):
        return True
    basename = parts[-1]
    if basename.endswith(_NON_PRODUCTION_EXTENSIONS):
        return True
    if basename == "conftest.py" or basename.startswith("test_"):
        return True
    if re.search(r"(?:_test|\.test|\.spec)\.[a-z0-9]+$", basename):
        return True
    if re.search(
        r"(?:[-_.]test|[-_.]report|test[-_.]report)\.(?:json|xml|html|csv|log)$",
        basename,
    ):
        return True
    return False


_GRAPH_CONSTRUCTION_QUERY_RE = re.compile(
    r"\b(?:graph[\s_-]*build(?:er|ing)?|graph[\s_-]*construct(?:ion)?|"
    r"graphbuilder|ingest_full_repo|_link_calls|neo4j)\b",
    re.I,
)


def is_graph_construction_query(query: str) -> bool:
    """Return whether the query specifically asks about graph construction / GraphBuilder."""
    return bool(_GRAPH_CONSTRUCTION_QUERY_RE.search(query))


_INDEXING_INGESTION_QUERY_RE = re.compile(
    r"\b(?:index(?:ing|er|ed)?|ingest(?:ion|ing|ed)?)\b",
    re.I,
)
_OTHER_FEATURE_QUERY_RE = re.compile(
    r"\b(?:chat|ask|impact|blast\s+radius|diagram|mermaid)\b",
    re.I,
)
_INDEXING_INGESTION_PATH_SEGMENTS = (
    "/workers/",
    "/core/indexing/",
    "/core/ingestion/",
    "/core/parser/",
    "/core/chunking/",
    "/core/embeddings/",
    "/core/vectors/",
)


def is_indexing_ingestion_query(query: str) -> bool:
    """Return whether a query asks about repository indexing/ingestion flow rather than chat/impact/diagrams."""
    if not is_call_chain_query(query) or _CALLERS_QUERY_RE.search(query):
        return False
    if _OTHER_FEATURE_QUERY_RE.search(query):
        return False
    return bool(_INDEXING_INGESTION_QUERY_RE.search(query))


_UNRELATED_INDEXING_PATH_SEGMENTS = (
    "/api/routes/chat.py",
    "/core/impact/",
    "/core/retrieval/",
)


_SEMANTIC_INDEXING_QUERY_RE = re.compile(
    r"\b(?:semantic[\s_-]*index(?:ing|er|ed)?|semanticindexer|"
    r"index_repository(?:_task)?|/repos/index|tei|"
    r"embed(?:ding|dings|_texts)?|qdrant|vector[\s_-]*store|"
    r"upsert(?:_chunks)?|chunk(?:ing|er)?)\b",
    re.I,
)
_GIT_INGESTION_QUERY_RE = re.compile(
    r"\b(?:ingest[\s_-]*git(?:_repo)?|git[\s_-]*ingest(?:ion|ing)?|/ingest/git|"
    r"git\s*(?:/|and|or|,)\s*zip[\s_-]*ingest(?:ion|ing)?)\b",
    re.I,
)
_ZIP_INGESTION_QUERY_RE = re.compile(
    r"\b(?:ingest[\s_-]*zip(?:_repo)?|zip[\s_-]*ingest(?:ion|ing)?|/ingest/zip|"
    r"git\s*(?:/|and|or|,)\s*zip[\s_-]*ingest(?:ion|ing)?)\b",
    re.I,
)


_EXCLUSION_CLAUSE_RE = re.compile(
    r"\b(?:exclud(?:e|es|ing|ed)|without|omit(?:ting|s|ted)?|ignore|ignoring|skip(?:ping)?|"
    r"do\s+not\s+(?:include|show|use|mix|combine)|don['’]?t\s+(?:include|show|use|mix|combine)|"
    r"not\s+including|rather\s+than|instead\s+of|separate\s+from|apart\s+from)\b"
    r"[^.;:?!]*",
    re.I,
)


def _strip_exclusion_clauses(query: str) -> str:
    """Remove negated/excluded clauses before detecting which pipeline(s) a query requests."""
    return _EXCLUSION_CLAUSE_RE.sub(" ", query)


def detect_execution_flow_scope(query: str) -> str | None:
    """Classify a forward call-chain query into an explicit execution pipeline scope."""
    if not is_call_chain_query(query) or _CALLERS_QUERY_RE.search(query):
        return None
    if _OTHER_FEATURE_QUERY_RE.search(query):
        return None
    positive_query = _strip_exclusion_clauses(query)
    mentions_graph = is_graph_construction_query(positive_query)
    mentions_semantic = bool(_SEMANTIC_INDEXING_QUERY_RE.search(positive_query))
    mentions_git = bool(_GIT_INGESTION_QUERY_RE.search(positive_query))
    mentions_zip = bool(_ZIP_INGESTION_QUERY_RE.search(positive_query))

    if mentions_git and not mentions_semantic and not mentions_zip and not mentions_graph:
        return "git_ingestion"
    if mentions_zip and not mentions_semantic and not mentions_git and not mentions_graph:
        return "zip_ingestion"
    if mentions_semantic and not mentions_git and not mentions_zip and not mentions_graph:
        return "semantic_indexing"
    if mentions_graph and not mentions_semantic and not mentions_git and not mentions_zip:
        return "graph_construction"
    if is_indexing_ingestion_query(positive_query):
        return "indexing_ingestion"
    return None


def _is_graph_builder_module(path: str | None) -> bool:
    if not path:
        return False
    norm_file = "/" + str(path).replace("\\", "/").split("::", 1)[0].strip().lstrip("./").casefold()
    return norm_file.endswith("/graph/builder.py") or norm_file == "/graph/builder.py"


def _is_git_or_zip_ingestion_entity(path: str | None) -> bool:
    if not path:
        return False
    raw = str(path).replace("\\", "/").strip()
    file_part, sep, symbol_part = raw.partition("::")
    norm_file = "/" + file_part.strip().lstrip("./").casefold()
    symbol_tail = symbol_part.rsplit("::", 1)[-1].strip().casefold() if sep else ""
    if norm_file.endswith("/api/routes/repos.py") and symbol_tail in {"ingest_git", "ingest_zip"}:
        return True
    if norm_file.endswith("/workers/tasks.py") and symbol_tail in {
        "ingest_git_repo",
        "ingest_zip_repo",
        "_run_pipeline",
    }:
        return True
    if "/core/ingestion/git_fetcher.py" in norm_file or "/core/ingestion/zip_handler.py" in norm_file:
        return True
    return False


def _is_semantic_indexing_only_entity(path: str | None) -> bool:
    if not path:
        return False
    raw = str(path).replace("\\", "/").strip()
    file_part, sep, symbol_part = raw.partition("::")
    norm_file = "/" + file_part.strip().lstrip("./").casefold()
    symbol_tail = symbol_part.rsplit("::", 1)[-1].strip().casefold() if sep else ""
    if norm_file.endswith("/api/routes/repos.py") and symbol_tail == "index_repository":
        return True
    if norm_file.endswith("/workers/tasks.py") and symbol_tail in {
        "index_repository_task",
        "_build_embedding_provider",
    }:
        return True
    if any(
        seg in norm_file
        for seg in ("/core/indexing/", "/core/vectors/indexer.py", "/core/embeddings/")
    ):
        return True
    return False


def is_excluded_for_execution_scope(path: str | None, scope: str | None) -> bool:
    """Return True when an entity path belongs to a different pipeline than the requested scope."""
    if not path or not scope:
        return False
    if scope in {"semantic_indexing", "git_ingestion", "zip_ingestion", "indexing_ingestion", "graph_construction"}:
        if is_unrelated_to_indexing_flow(path):
            return True
    if scope == "semantic_indexing":
        # Exclude GraphBuilder relationship-construction subtrees and Git/ZIP ingestion routes.
        # Filtering is strictly by module/pipeline scope (never by method-name substrings like 'import').
        if _is_graph_builder_module(path):
            return True
        if _is_git_or_zip_ingestion_entity(path):
            return True
    elif scope == "git_ingestion":
        raw = str(path).replace("\\", "/").strip()
        file_part, sep, symbol_part = raw.partition("::")
        norm_file = "/" + file_part.strip().lstrip("./").casefold()
        symbol_tail = symbol_part.rsplit("::", 1)[-1].strip().casefold() if sep else ""
        if norm_file.endswith("/api/routes/repos.py") and symbol_tail == "ingest_zip":
            return True
        if norm_file.endswith("/workers/tasks.py") and symbol_tail == "ingest_zip_repo":
            return True
        if "/core/ingestion/zip_handler.py" in norm_file:
            return True
    elif scope == "zip_ingestion":
        raw = str(path).replace("\\", "/").strip()
        file_part, sep, symbol_part = raw.partition("::")
        norm_file = "/" + file_part.strip().lstrip("./").casefold()
        symbol_tail = symbol_part.rsplit("::", 1)[-1].strip().casefold() if sep else ""
        if norm_file.endswith("/api/routes/repos.py") and symbol_tail == "ingest_git":
            return True
        if norm_file.endswith("/workers/tasks.py") and symbol_tail == "ingest_git_repo":
            return True
        if "/core/ingestion/git_fetcher.py" in norm_file:
            return True
    return False


def is_unrelated_to_indexing_flow(path: str | None) -> bool:
    """Return True for chat, impact, retrieval-internal, or GraphBuilder::list_repositories paths."""
    if not path:
        return False
    raw = str(path).replace("\\", "/").strip()
    file_part, sep, symbol_part = raw.partition("::")
    norm_file = "/" + file_part.strip().lstrip("./").casefold()
    if any(segment in norm_file for segment in _UNRELATED_INDEXING_PATH_SEGMENTS):
        return True
    symbol_tail = symbol_part.rsplit("::", 1)[-1].strip().casefold() if sep else ""
    if (
        (norm_file.endswith("/graph/builder.py") or norm_file == "/graph/builder.py")
        and symbol_tail == "list_repositories"
    ):
        return True
    return False


def is_indexing_ingestion_path(path: str | None) -> bool:
    """Return whether a file path or entity ID belongs to repository indexing/ingestion modules."""
    if not path:
        return False
    normalized = "/" + str(path).replace("\\", "/").split("::", 1)[0].strip().lstrip("./").casefold()
    if normalized.endswith("/api/routes/repos.py"):
        return True
    return any(segment in normalized for segment in _INDEXING_INGESTION_PATH_SEGMENTS)


def should_filter_non_production(query: str) -> bool:
    """Exclude tests, fixtures, examples, and docs for forward execution-flow queries unless requested."""
    if not is_call_chain_query(query) or _CALLERS_QUERY_RE.search(query):
        return False
    if _NON_PRODUCTION_REQUEST_RE.search(query):
        return False
    return True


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

    if should_filter_non_production(query):
        items = [
            item
            for item in items
            if not is_non_production_path(_readme_evidence_path(item))
            and not any(is_non_production_path(entity_id) for entity_id in item.path.entity_ids)
        ]

    execution_scope = detect_execution_flow_scope(query)
    if execution_scope is not None:
        items = [
            item
            for item in items
            if not is_excluded_for_execution_scope(_readme_evidence_path(item), execution_scope)
            and not any(
                is_excluded_for_execution_scope(entity_id, execution_scope)
                for entity_id in item.path.entity_ids
            )
        ]
    elif is_indexing_ingestion_query(query):
        items = [
            item
            for item in items
            if not is_unrelated_to_indexing_flow(_readme_evidence_path(item))
            and not any(is_unrelated_to_indexing_flow(entity_id) for entity_id in item.path.entity_ids)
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
        # Strictly exclude unrelated relationship types from execution-flow paths.
        items = [item for item in items if _is_calls_path(item)]
        if _CALLERS_QUERY_RE.search(query):
            items = [
                item
                for item in items
                if item.path.directions
                and all(direction == "incoming" for direction in item.path.directions)
            ]
        else:
            items = [
                item
                for item in items
                if item.path.directions
                and all(direction == "outgoing" for direction in item.path.directions)
            ]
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
    """Filter README chunks (when requested), non-production files, and out-of-scope pipeline paths."""
    exclude_readme = readme_exclusion_requested(query)
    exclude_non_prod = should_filter_non_production(query)
    execution_scope = detect_execution_flow_scope(query)
    exclude_unrelated_indexing = is_indexing_ingestion_query(query)
    if (
        not exclude_readme
        and not exclude_non_prod
        and execution_scope is None
        and not exclude_unrelated_indexing
    ):
        return response

    def _scope_excluded(path: str | None) -> bool:
        if execution_scope is not None:
            return is_excluded_for_execution_scope(path, execution_scope)
        if exclude_unrelated_indexing:
            return is_unrelated_to_indexing_flow(path)
        return False

    if exclude_readme:
        graph_evidence = filter_graph_evidence(response.graph_evidence, query)
    else:
        graph_evidence = [
            item
            for item in response.graph_evidence
            if (
                not exclude_non_prod
                or (
                    not is_non_production_path(_readme_evidence_path(item))
                    and not any(is_non_production_path(entity_id) for entity_id in item.path.entity_ids)
                )
            )
            and not _scope_excluded(_readme_evidence_path(item))
            and not any(_scope_excluded(entity_id) for entity_id in item.path.entity_ids)
        ]
    return response.model_copy(
        update={
            "items": [
                item
                for item in response.items
                if (not exclude_readme or not is_readme_path(item.file_path))
                and (not exclude_non_prod or not is_non_production_path(item.file_path))
                and not _scope_excluded(item.entity_id or item.file_path)
            ],
            "graph_evidence": graph_evidence,
        }
    )


_FRONTEND_QUERY_RE = re.compile(
    r"\b(?:front[\s_-]*end|react|jsx|tsx|components?|hooks?|contexts?|"
    r"pages?|ui|vite|tailwind|css|stylesheet|html|package\.json|spa|"
    r"client[\s_-]*side|navbar|sidebar|dashboard\s+page|browser\s+ui)\b",
    re.I,
)

_BACKEND_QUERY_RE = re.compile(
    r"\b(?:back[\s_-]*end|python|fastapi|flask|django|endpoint|api\s+route|"
    r"router|database|sql|neo4j|qdrant|redis|celery|onnx|server[\s_-]*side)\b",
    re.I,
)

_FRONTEND_DIR_SEGMENTS = frozenset(
    {"frontend", "client", "web", "ui", "components", "pages", "hooks"}
)

_FRONTEND_SOURCE_EXTENSIONS = (".jsx", ".tsx", ".js", ".ts", ".css", ".html")

_FRONTEND_CONFIG_NAMES = frozenset(
    {
        "package.json",
        "tsconfig.json",
        "vite.config.js",
        "vite.config.ts",
        "eslint.config.js",
        "tailwind.config.js",
        "tailwind.config.ts",
    }
)


_IMPLEMENTATION_DETAIL_QUERY_RE = re.compile(
    r"\b(?:embed(?:ded|ding|dings|_texts)?|upsert(?:_chunks)?|"
    r"persist(?:ed|ence|ing)?|normalize(?:d|s|ation)?|"
    r"point\s+struct(?:ure)?|payload(?:\s+(?:schema|fields?))?|"
    r"chunk(?:s|ed|ing|er)?|batch(?:ing|es)?|"
    r"create(?:d|s|ing)?\s+(?:the\s+)?collection|collection\s+(?:creation|setup)|"
    r"ensure_collection|format_chunk_for_embedding)\b",
    re.I,
)

_IMPLEMENTATION_DETAIL_INTENT_RE = re.compile(
    r"\b(?:implement(?:ation|ed|ing)?|source\s+code|code[\s-]*level|"
    r"internals?|mechanism|"
    r"how\b[\s\S]{0,100}\b(?:embed(?:ded|ding|_texts)?|"
    r"persist(?:ed|ence|ing)?|upsert(?:_chunks)?|normalize(?:d|s|ation)?|"
    r"chunk(?:s|ed|ing|er)?|batch(?:ing|es)?|create(?:d|s|ing)?\s+the\s+collection)\b)",
    re.I,
)

_EMBEDDING_CONCEPT_RE = re.compile(
    r"\b(?:embed(?:ded|ding|dings|_texts)?|tei|provider|normalize|bge[\s_-]*m3)\b",
    re.I,
)
_INDEXING_CONCEPT_RE = re.compile(
    r"\b(?:semantic[\s_-]*index(?:ing|er)?|index(?:ing|er)?|chunk(?:s|ed|ing|er)?|parse|parsing)\b",
    re.I,
)
_VECTOR_STORE_CONCEPT_RE = re.compile(
    r"\b(?:qdrant|upsert(?:_chunks)?|persist(?:ed|ence|ing)?|vector[\s_-]*store|"
    r"point(?:s|\s+struct)?|payload|collection|store|storage)\b",
    re.I,
)


def is_implementation_detail_query(query: str) -> bool:
    """Return True for concrete mechanisms, not technology or pipeline names alone."""
    if _IMPLEMENTATION_DETAIL_INTENT_RE.search(query):
        return True
    if is_call_chain_query(query):
        return False
    return bool(_IMPLEMENTATION_DETAIL_QUERY_RE.search(query))


def is_semantic_indexing_query(query: str) -> bool:
    """Return whether a query explicitly concerns semantic-indexing components."""
    return bool(_SEMANTIC_INDEXING_QUERY_RE.search(_strip_exclusion_clauses(query)))


def extract_implementation_lookup_symbols(query: str) -> list[str]:
    """Map technical implementation concepts in a query to candidate symbol names for exact lookup."""
    symbols: list[str] = []
    if _EMBEDDING_CONCEPT_RE.search(query):
        symbols.extend(
            [
                "_build_embedding_provider",
                "TEIEmbeddingProvider",
                "DualModeEmbeddingProvider",
                "embed_texts",
                "normalize_vector",
                "format_chunk_for_embedding",
            ]
        )
    if _INDEXING_CONCEPT_RE.search(query):
        symbols.extend(
            [
                "SemanticIndexer",
                "index_file",
                "chunk_source_file",
                "_chunks_for_text",
                "_index_repository_locked",
            ]
        )
    if _VECTOR_STORE_CONCEPT_RE.search(query):
        symbols.extend(
            [
                "QdrantVectorStore",
                "upsert",
                "ensure_collection",
            ]
        )
    return list(dict.fromkeys(symbols))


_RETRY_FAILURE_QUERY_RE = re.compile(
    r"\b(?:retr(?:y|ies|yable|ying)|fail(?:ed|ure|ures|ing)?|error(?:s)?|exception(?:s)?|"
    r"task[\s_-]*history|observability|lifecycle|status|progress|history)\b",
    re.I,
)
_CLEANUP_QUERY_RE = re.compile(
    r"\b(?:clean[\s_-]*up|delet(?:e|es|ed|ing|ion)|stale|missing[\s_-]*files|"
    r"remov(?:e|es|ed|ing|al)|maintenance|reconcil(?:e|ed|ing|iation))\b",
    re.I,
)
_SEMANTIC_TASK_HISTORY_PATH_SEGMENT = "/core/task_history.py"
_SEMANTIC_RETRY_WORKER_SYMBOLS = frozenset(
    {
        "_is_retryable_index_error",
        "_record_retry_or_failure",
        "_task_error_message",
    }
)
_SEMANTIC_CLEANUP_STORE_SYMBOLS = frozenset(
    {
        "delete_missing_files",
        "delete_file",
        "delete_stale_file_revision",
        "list_repository_files",
        "_delete",
        "_delete_filter",
        "_models",
    }
)


def is_semantic_indexing_noise_entity(path: str | None, query: str) -> bool:
    """Return True for task-history, retry/failure, or Qdrant cleanup helpers unless requested."""
    if not path:
        return False
    raw = str(path).replace("\\", "/").strip()
    file_part, sep, symbol_part = raw.partition("::")
    norm_file = "/" + file_part.strip().lstrip("./").casefold()
    symbol_tail = symbol_part.rsplit("::", 1)[-1].strip().casefold() if sep else ""

    if not _RETRY_FAILURE_QUERY_RE.search(query):
        if _SEMANTIC_TASK_HISTORY_PATH_SEGMENT in norm_file:
            return True
        if norm_file.endswith("/workers/tasks.py") and symbol_tail in _SEMANTIC_RETRY_WORKER_SYMBOLS:
            return True

    if not _CLEANUP_QUERY_RE.search(query):
        if "/core/vectors/store.py" in norm_file and symbol_tail in _SEMANTIC_CLEANUP_STORE_SYMBOLS:
            return True

    return False


def filter_semantic_indexing_noise_evidence(
    evidence: Iterable[GraphEvidence],
    query: str,
) -> list[GraphEvidence]:
    """Exclude noise endpoints without discarding production paths through them."""
    return [
        item
        for item in evidence
        if not is_semantic_indexing_noise_entity(
            item.entity_id or _readme_evidence_path(item), query
        )
    ]


def is_frontend_query(query: str) -> bool:
    """Return True when a query mentions frontend UI, React, components, or web assets."""
    return bool(_FRONTEND_QUERY_RE.search(query))


def is_frontend_only_query(query: str) -> bool:
    """Return True when a query targets frontend code without explicitly asking about backend."""
    return is_frontend_query(query) and not bool(_BACKEND_QUERY_RE.search(query))


def is_frontend_path(path: str | None) -> bool:
    """Recognize frontend source, component, style, markup, and config paths."""
    if not path:
        return False
    normalized = str(path).replace("\\", "/").split("::", 1)[0].strip().lstrip("./")
    if not normalized or is_readme_path(normalized):
        return False
    parts = [part.casefold() for part in normalized.split("/") if part]
    if not parts:
        return False
    basename = parts[-1]
    if basename.endswith(_NON_PRODUCTION_EXTENSIONS):
        return False
    if basename in _FRONTEND_CONFIG_NAMES:
        return True
    if any(segment in _FRONTEND_DIR_SEGMENTS for segment in parts[:-1]):
        return True
    return basename.endswith(_FRONTEND_SOURCE_EXTENSIONS)


def filter_readme_hits(hits: Iterable[Any], query: str) -> list[Any]:
    """Filter vector hits using their file_path payload while preserving order."""
    exclude_readme = readme_exclusion_requested(query)
    exclude_non_prod = should_filter_non_production(query)
    if not exclude_readme and not exclude_non_prod:
        return list(hits)
    return [
        hit
        for hit in hits
        if (
            not exclude_readme
            or not is_readme_path((getattr(hit, "payload", None) or {}).get("file_path"))
        )
        and (
            not exclude_non_prod
            or not is_non_production_path((getattr(hit, "payload", None) or {}).get("file_path"))
        )
    ]
