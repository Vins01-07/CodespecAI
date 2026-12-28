"""Repository-independent extraction of candidate code symbols from natural-language queries."""

from __future__ import annotations

import re

_BACKTICK_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]*)`")
_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_DOTTED_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+)\b")
_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{1,})\b")
_CAMEL_RE = re.compile(r"[a-z][A-Z]|[A-Z][a-z]+[A-Z]")

_STOPWORDS = frozenset(
    {
        "about",
        "after",
        "all",
        "also",
        "and",
        "any",
        "are",
        "based",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "call",
        "called",
        "caller",
        "callers",
        "calling",
        "calls",
        "can",
        "chain",
        "chains",
        "class",
        "classes",
        "code",
        "could",
        "define",
        "defined",
        "defines",
        "definition",
        "describe",
        "did",
        "does",
        "doing",
        "done",
        "each",
        "end",
        "every",
        "evidence",
        "exact",
        "execution",
        "explain",
        "file",
        "files",
        "find",
        "flow",
        "flows",
        "for",
        "from",
        "function",
        "functions",
        "get",
        "give",
        "has",
        "have",
        "having",
        "here",
        "how",
        "impl",
        "implementation",
        "implemented",
        "import",
        "imported",
        "imports",
        "include",
        "included",
        "including",
        "into",
        "its",
        "just",
        "level",
        "line",
        "lines",
        "list",
        "made",
        "make",
        "many",
        "may",
        "method",
        "methods",
        "might",
        "module",
        "modules",
        "more",
        "most",
        "must",
        "name",
        "named",
        "nested",
        "next",
        "not",
        "only",
        "order",
        "other",
        "our",
        "out",
        "output",
        "over",
        "part",
        "path",
        "paths",
        "please",
        "readme",
        "repo",
        "repository",
        "return",
        "returned",
        "returning",
        "returns",
        "run",
        "runs",
        "same",
        "see",
        "should",
        "show",
        "shows",
        "some",
        "source",
        "start",
        "starts",
        "step",
        "steps",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "trace",
        "under",
        "use",
        "used",
        "uses",
        "using",
        "values",
        "was",
        "way",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "within",
        "without",
        "work",
        "works",
        "would",
        "your",
    }
)


def extract_query_symbols(query: str, max_symbols: int = 20) -> list[str]:
    """Extract candidate symbol names from a query, prioritizing code-shaped identifiers."""
    if not query or not query.strip():
        return []

    ordered: list[str] = []
    seen: set[str] = set()

    def add(symbol: str) -> None:
        cleaned = symbol.strip()
        if not cleaned or cleaned in seen:
            return
        if cleaned.casefold() in _STOPWORDS:
            return
        seen.add(cleaned)
        ordered.append(cleaned)

    # 1. Explicitly backticked symbols
    for match in _BACKTICK_RE.findall(query):
        tail = match.rsplit(".", 1)[-1]
        add(tail)

    # 2. Explicit call syntax: foo(...)
    for match in _CALL_RE.findall(query):
        add(match)

    # 3. Dotted references: module.func -> func
    for match in _DOTTED_RE.findall(query):
        tail = match.rsplit(".", 1)[-1]
        add(tail)

    # 4. snake_case and camelCase/PascalCase identifiers
    for token in _IDENT_RE.findall(query):
        if "_" in token or _CAMEL_RE.search(token):
            add(token)

    # 5. Any remaining non-stopword identifier tokens (>= 3 chars)
    for token in _IDENT_RE.findall(query):
        if len(token) >= 3:
            add(token)

    return ordered[:max_symbols]


_FILE_EXTENSIONS = frozenset(
    {
        "py", "js", "jsx", "ts", "tsx", "java", "go", "cs",
        "json", "md", "yaml", "yml", "txt", "toml", "ini", "cfg", "csv", "html", "css",
    }
)


def extract_explicit_code_symbols(query: str, max_symbols: int = 20) -> list[str]:
    """Extract only code-shaped identifiers explicitly referenced in a query.

    Unlike extract_query_symbols(), excludes plain natural-language words so
    conceptual questions do not trigger missing-symbol notices.
    """
    if not query or not query.strip():
        return []

    ordered: list[str] = []
    seen: set[str] = set()

    def add(symbol: str) -> None:
        cleaned = symbol.strip()
        if not cleaned or cleaned in seen:
            return
        if cleaned.casefold() in _STOPWORDS:
            return
        seen.add(cleaned)
        ordered.append(cleaned)

    dotted_prefixes: set[str] = set()

    for match in _BACKTICK_RE.findall(query):
        parts = match.split(".")
        if len(parts) > 1 and parts[-1].lower() in _FILE_EXTENSIONS:
            dotted_prefixes.update(parts)
            continue
        if len(parts) > 1:
            dotted_prefixes.update(parts[:-1])
        add(parts[-1])

    for match in _CALL_RE.findall(query):
        add(match)

    for match in _DOTTED_RE.findall(query):
        parts = match.split(".")
        if len(parts) > 1 and parts[-1].lower() in _FILE_EXTENSIONS:
            dotted_prefixes.update(parts)
            continue
        if len(parts) > 1:
            dotted_prefixes.update(parts[:-1])
        add(parts[-1])

    for token in _IDENT_RE.findall(query):
        if token in dotted_prefixes:
            continue
        if "_" in token or _CAMEL_RE.search(token):
            add(token)

    return ordered[:max_symbols]
