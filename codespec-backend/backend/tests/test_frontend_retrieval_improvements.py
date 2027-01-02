"""Regression tests for frontend retrieval, embedding context, symbol extraction, and static indexing."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.chunking.models import CodeChunk
from app.core.chunking.service import CodeChunker
from app.core.indexing.service import RepositoryIndexingService
from app.core.ingestion.filters import is_indexable_static_file
from app.core.ingestion.scanner import RepoScanner
from app.core.parser.registry import ParserRegistry
from app.core.repository_identity import repository_id
from app.core.retrieval.filtering import (
    is_frontend_only_query,
    is_frontend_path,
    is_frontend_query,
)
from app.core.retrieval.service import HybridRetrievalService
from app.core.retrieval.symbols import extract_query_symbols
from app.core.vectors.indexer import SemanticIndexer, format_chunk_for_embedding
from app.core.vectors.store import VectorHit
from app.models.retrieval import GraphEvidence, RetrievalGraphPath


def test_format_chunk_for_embedding_adds_context_without_mutating_chunk():
    raw_text = "export default function Dashboard() {\n  return <div />;\n}\n"
    chunk = CodeChunk(
        chunk_id="cid-1",
        repository_id="repo-1",
        file_path="frontend/src/components/Dashboard.jsx",
        entity_id="frontend/src/components/Dashboard.jsx::Dashboard",
        entity_name="Dashboard",
        entity_type="function",
        language="javascript",
        start_line=10,
        end_line=12,
        chunk_index=0,
        content_hash="hash-1",
        file_revision="rev-1",
        text=raw_text,
    )

    embedded = format_chunk_for_embedding(chunk)
    assert embedded.startswith(
        "File: frontend/src/components/Dashboard.jsx | Language: javascript | Function: Dashboard\n"
    )
    assert embedded.endswith(raw_text)
    assert chunk.text == raw_text
    assert (chunk.start_line, chunk.end_line) == (10, 12)


def test_semantic_indexer_embeds_context_and_stores_original_text():
    seen_embed_inputs: list[str] = []
    stored_chunks: list[CodeChunk] = []

    class _Embed:
        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            seen_embed_inputs.extend(texts)
            return [[0.1, 0.2] for _ in texts]

    class _Store:
        def upsert(self, chunks: list[CodeChunk], vectors: list[list[float]]) -> None:
            stored_chunks.extend(chunks)

        def has_file_revision_chunks(self, *args) -> bool:
            return False

        def delete_stale_file_revision(self, repo_key: str, file_path: str, file_revision: str) -> None:
            return None

        def delete_file(self, repo_key: str, file_path: str) -> None:
            return None

    raw = "def helper():\n    return 42\n"
    chunk = CodeChunk(
        chunk_id="cid-2",
        repository_id="repo-1",
        file_path="backend/utils.py",
        entity_id="backend/utils.py::helper",
        entity_name="helper",
        entity_type="function",
        language="python",
        start_line=4,
        end_line=5,
        chunk_index=0,
        content_hash="hash-2",
        file_revision="rev-2",
        text=raw,
    )

    count = SemanticIndexer(_Embed(), _Store()).index_file(
        "repo-1", "backend/utils.py", "rev-2", [chunk]
    )
    assert count == 1
    assert "File: backend/utils.py" in seen_embed_inputs[0]
    assert "Language: python" in seen_embed_inputs[0]
    assert stored_chunks[0].text == raw
    assert (stored_chunks[0].start_line, stored_chunks[0].end_line) == (4, 5)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Do not infer missing frontend components", []),
        ("Explain how the frontend dashboard renders user data", []),
        ("How does ONNXClient handle inference?", ["ONNXClient"]),
        ("Explain `Dashboard` and useAuth() in frontend/src/App.jsx", ["Dashboard", "useAuth"]),
        ("Trace analyze_bias -> combine_scores", ["analyze_bias", "combine_scores"]),
    ],
)
def test_extract_query_symbols_ignores_ordinary_english_words(query: str, expected: list[str]):
    assert extract_query_symbols(query) == expected


def test_frontend_query_and_path_helpers():
    assert is_frontend_query("Explain the React frontend components")
    assert is_frontend_only_query("Explain the React frontend components")
    assert is_frontend_query("How does the frontend call the backend API?")
    assert not is_frontend_only_query("How does the frontend call the backend API?")
    assert not is_frontend_query("How does ONNXClient infer labels in Python?")

    assert is_frontend_path("frontend/src/components/Dashboard.jsx")
    assert is_frontend_path("frontend/src/App.css")
    assert is_frontend_path("frontend/package.json")
    assert is_frontend_path("frontend/index.html")
    assert not is_frontend_path("README.md")
    assert not is_frontend_path("backend/models/onnx_client.py")


def test_frontend_query_prefers_frontend_files_over_readme_and_unrelated_backend():
    repo_url = "https://github.com/example/Truthlens.git"
    repo_key = repository_id(repo_url)

    def _hit(pid: str, fp: str, name: str, etype: str, lang: str, text: str, score: float) -> VectorHit:
        return VectorHit(
            point_id=pid,
            score=score,
            payload={
                "repository_id": repo_key,
                "file_path": fp,
                "entity_id": f"{fp}::{name}",
                "entity_name": name,
                "entity_type": etype,
                "language": lang,
                "start_line": 1,
                "end_line": 10,
                "text": text,
            },
        )

    all_hits = [
        _hit("readme-1", "README.md", "Navigate to frontend", "doc_section", "markdown", "cd frontend/public", 0.55),
        _hit("be-1", "backend/models/onnx_client.py", "infer", "method", "python", "def infer(): pass", 0.54),
        _hit("be-2", "backend/services/persistence_service.py", "_ensure_db", "function", "python", "def _ensure_db(): pass", 0.53),
        _hit("fe-1", "frontend/src/App.jsx", "App", "function", "javascript", "function App() { return <Dashboard />; }", 0.48),
        _hit("fe-2", "frontend/src/components/Dashboard.jsx", "Dashboard", "function", "javascript", "export default function Dashboard() {}", 0.47),
        _hit("fe-3", "frontend/package.json", "package.json", "config", "json", '{"name": "truthlens-frontend"}', 0.45),
    ]

    class _Embed:
        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    class _Store:
        def search(self, rkey, vector, top_k, score_threshold):
            return all_hits[:top_k]

        def get_chunks_for_entity_names(self, rkey, names, limit=100):
            return [h for h in all_hits if h.payload["entity_name"] in set(names)][:limit]

        def get_chunks_for_entities(self, rkey, entity_ids, limit=500):
            return [h for h in all_hits if h.payload["entity_id"] in set(entity_ids)][:limit]

    seen_seeds: list[str] = []

    class _Graph:
        def find_entities_by_name(self, url, names, limit=50):
            return [
                h.payload["entity_id"]
                for h in all_hits
                if h.payload["entity_name"] in set(names)
            ][:limit]

        def expand(self, url, seed_entity_ids, depth=1, limit=100):
            seen_seeds.extend(seed_entity_ids)
            return [
                GraphEvidence(
                    entity_id="frontend/src/components/Dashboard.jsx::Dashboard",
                    entity_kind="Function",
                    entity_name="Dashboard",
                    file_path="frontend/src/components/Dashboard.jsx",
                    line_start=1,
                    line_end=10,
                    rank=1,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "frontend/src/App.jsx::App",
                            "frontend/src/components/Dashboard.jsx::Dashboard",
                        ],
                        relationships=["CALLS"],
                        directions=["outgoing"],
                        depth=1,
                    ),
                ),
                GraphEvidence(
                    entity_id="backend/models/onnx_client.py::infer",
                    entity_kind="Function",
                    entity_name="infer",
                    file_path="backend/models/onnx_client.py",
                    line_start=1,
                    line_end=10,
                    rank=2,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/persistence_service.py::_ensure_db",
                            "backend/models/onnx_client.py::infer",
                        ],
                        relationships=["CALLS"],
                        directions=["outgoing"],
                        depth=1,
                    ),
                ),
            ]

    service = HybridRetrievalService(_Embed(), _Store(), _Graph())
    query = "Explain the React frontend architecture. Do not infer missing components."
    res = service.search(repo_url, query, top_k=3, graph_depth=1)

    assert all(is_frontend_path(item.file_path) for item in res.items)
    assert all(is_frontend_path(seed) for seed in seen_seeds)
    assert all(is_frontend_path(ev.file_path) for ev in res.graph_evidence)
    assert not any(item.file_path == "backend/models/onnx_client.py" for item in res.items)
    assert not any(item.file_path == "README.md" for item in res.items)


def test_static_file_filters_and_indexing(tmp_path: Path):
    (tmp_path / "frontend" / "src").mkdir(parents=True)
    (tmp_path / "frontend" / "node_modules" / "pkg").mkdir(parents=True)

    css_file = tmp_path / "frontend" / "src" / "App.css"
    css_file.write_text(".app {\n  display: flex;\n  color: #fff;\n}\n", encoding="utf-8")

    pkg_file = tmp_path / "frontend" / "package.json"
    pkg_file.write_text('{\n  "name": "truthlens",\n  "version": "1.0.0"\n}\n', encoding="utf-8")

    html_file = tmp_path / "frontend" / "index.html"
    html_file.write_text('<!doctype html>\n<html><body><div id="root"></div></body></html>\n', encoding="utf-8")

    lock_file = tmp_path / "frontend" / "package-lock.json"
    lock_file.write_text('{"lockfileVersion": 3}\n', encoding="utf-8")

    min_css = tmp_path / "frontend" / "src" / "vendor.min.css"
    min_css.write_text(".a{color:red}", encoding="utf-8")

    nm_json = tmp_path / "frontend" / "node_modules" / "pkg" / "package.json"
    nm_json.write_text('{"name": "pkg"}\n', encoding="utf-8")

    assert is_indexable_static_file(css_file)
    assert is_indexable_static_file(pkg_file)
    assert is_indexable_static_file(html_file)
    assert not is_indexable_static_file(lock_file)
    assert not is_indexable_static_file(min_css)
    assert not is_indexable_static_file(nm_json)

    chunker = CodeChunker(min_chunk_chars=1)
    css_chunks = chunker.chunk_static_file("repo-key", tmp_path, "frontend/src/App.css")
    assert css_chunks[0].language == "css"
    assert css_chunks[0].entity_type == "stylesheet"
    assert (css_chunks[0].start_line, css_chunks[0].end_line) == (1, 4)

    json_chunks = chunker.chunk_static_file("repo-key", tmp_path, "frontend/package.json")
    assert json_chunks[0].language == "json"
    assert json_chunks[0].entity_type == "config"

    html_chunks = chunker.chunk_static_file("repo-key", tmp_path, "frontend/index.html")
    assert html_chunks[0].language == "html"
    assert html_chunks[0].entity_type == "markup"

    indexed_files: list[str] = []

    class _FakeIndexer:
        def index_file(self, repo_key, file_path, file_revision, chunks):
            indexed_files.append(file_path)
            return len(chunks)

    class _FakeStore:
        def delete_missing_files(self, repo_key, indexed_paths):
            return None

    svc = RepositoryIndexingService(
        scanner=RepoScanner(),
        parser_registry=ParserRegistry(),
        chunker=chunker,
        indexer=_FakeIndexer(),
        vector_store=_FakeStore(),
        max_file_bytes=2_000_000,
    )
    res = svc.index_repository(tmp_path, "https://example.com/repo.git")
    assert res["status"] == "complete"
    assert res["failed_files"] == 0
    assert set(indexed_files) == {
        "frontend/index.html",
        "frontend/package.json",
        "frontend/src/App.css",
    }
