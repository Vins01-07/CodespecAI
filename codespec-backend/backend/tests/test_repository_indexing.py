from pathlib import Path
from types import SimpleNamespace

from app.core.chunking.service import ChunkingError
from app.core.indexing.service import RepositoryIndexingService


class FakeScanner:
    def __init__(self, paths=None):
        self._paths = paths

    def scan(self, root):
        if self._paths is not None:
            return [root / p for p in self._paths]
        return [root / "src" / "valid.py"]


class FakeRegistry:
    def __init__(self, summaries=None):
        self._summaries = summaries or {}

    def parse_file(self, path, base_dir):
        rel = path.relative_to(base_dir).as_posix()
        return self._summaries.get(rel)


class FakeChunker:
    def __init__(self, errors=None):
        self._errors = errors or {}

    def chunk_markdown_file(self, repo_url, root, relative_path):
        raise AssertionError("No markdown files expected")

    def chunk_source_file(self, repo_url, root, summary):
        err = self._errors.get(summary.path)
        if err is not None:
            raise err
        return [SimpleNamespace(file_revision="rev-1")]


class FakeIndexer:
    def __init__(self, fail_on=None):
        self._fail_on = fail_on or {}
        self.indexed = []

    def index_file(self, repository_key, relative_path, file_revision, chunks):
        if relative_path in self._fail_on:
            raise self._fail_on[relative_path]
        self.indexed.append(relative_path)
        return len(chunks)


class FakeStore:
    def __init__(self):
        self.reconciled = None

    def delete_missing_files(self, repository_key, current_file_paths):
        self.reconciled = (repository_key, current_file_paths)


def test_repository_partial_parse_failure_does_not_prune_existing_index(tmp_path: Path):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "valid.py").write_text("def run(): pass", encoding="utf-8")
    store = FakeStore()
    service = RepositoryIndexingService(
        FakeScanner(), FakeRegistry(), FakeChunker(), FakeIndexer(), store, 100000
    )

    result = service.index_repository(tmp_path, "repo-url")

    assert result["status"] == "partial"
    assert result["failed_files"] == 1
    assert result["failed_file_details"] == [
        {
            "file_path": "src/valid.py",
            "reason": "Parser returned no summary",
            "error_type": "ParserReturnedNoSummary",
        }
    ]
    assert store.reconciled is None


def test_repository_indexing_records_all_failure_categories_and_partial_status(tmp_path: Path):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "ok.py").write_text("def ok(): return 1", encoding="utf-8")
    (source_dir / "large.py").write_text("x" * 200, encoding="utf-8")
    (source_dir / "noparse.py").write_text("def bad(): pass", encoding="utf-8")
    (source_dir / "badchunk.py").write_text("def c(): pass", encoding="utf-8")
    (source_dir / "boom.py").write_text("def b(): pass", encoding="utf-8")

    rel_paths = [
        "src/ok.py",
        "src/large.py",
        "src/noparse.py",
        "src/badchunk.py",
        "src/boom.py",
    ]
    summaries = {
        "src/ok.py": SimpleNamespace(path="src/ok.py"),
        "src/badchunk.py": SimpleNamespace(path="src/badchunk.py"),
        "src/boom.py": SimpleNamespace(path="src/boom.py"),
    }
    chunk_errors = {
        "src/badchunk.py": ChunkingError("AST chunking failed"),
    }
    indexer = FakeIndexer(fail_on={"src/boom.py": RuntimeError("unexpected embedding failure")})
    store = FakeStore()

    service = RepositoryIndexingService(
        FakeScanner(rel_paths),
        FakeRegistry(summaries),
        FakeChunker(chunk_errors),
        indexer,
        store,
        max_file_bytes=50,
    )

    result = service.index_repository(tmp_path, "https://example.test/repo")

    assert result["status"] == "partial"
    assert result["files_scanned"] == 5
    assert result["files_indexed"] == 1
    assert result["chunks_indexed"] == 1
    assert result["failed_files"] == 4
    assert len(result["failed_file_details"]) == result["failed_files"]
    assert indexer.indexed == ["src/ok.py"]
    assert store.reconciled is None

    by_path = {item["file_path"]: item for item in result["failed_file_details"]}
    assert by_path["src/large.py"] == {
        "file_path": "src/large.py",
        "reason": "File size exceeds max_file_bytes (50)",
        "error_type": "FileTooLarge",
    }
    assert by_path["src/noparse.py"] == {
        "file_path": "src/noparse.py",
        "reason": "Parser returned no summary",
        "error_type": "ParserReturnedNoSummary",
    }
    assert by_path["src/badchunk.py"] == {
        "file_path": "src/badchunk.py",
        "reason": "AST chunking failed",
        "error_type": "ChunkingError",
    }
    assert by_path["src/boom.py"] == {
        "file_path": "src/boom.py",
        "reason": "unexpected embedding failure",
        "error_type": "RuntimeError",
    }


def test_repository_complete_indexing_returns_empty_failed_details_and_prunes(tmp_path: Path):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "ok.py").write_text("def ok(): return 1", encoding="utf-8")

    store = FakeStore()
    indexer = FakeIndexer()
    service = RepositoryIndexingService(
        FakeScanner(["src/ok.py"]),
        FakeRegistry({"src/ok.py": SimpleNamespace(path="src/ok.py")}),
        FakeChunker(),
        indexer,
        store,
        max_file_bytes=100000,
    )

    result = service.index_repository(tmp_path, "https://example.test/repo")

    assert result["status"] == "complete"
    assert result["files_scanned"] == 1
    assert result["files_indexed"] == 1
    assert result["chunks_indexed"] == 1
    assert result["failed_files"] == 0
    assert result["failed_file_details"] == []
    assert store.reconciled is not None
    assert store.reconciled[1] == {"src/ok.py"}