import hashlib
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest

from qdrant_client import QdrantClient

from app.core.chunking.service import ChunkingError
from app.core.chunking.models import CodeChunk
from app.core.embeddings.service import TransientEmbeddingError
from app.core.indexing.service import RepositoryIndexingService
from app.core.repository_identity import repository_id
from app.core.vectors.indexer import SemanticIndexer
from app.core.vectors.store import QdrantVectorStore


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


class RevisionChunker:
    def chunk_source_file(self, repo_url, root, summary):
        file_path = summary.path
        text = (root / file_path).read_text(encoding="utf-8")
        file_revision = hashlib.sha256(text.encode("utf-8")).hexdigest()
        repository_key = repository_id(repo_url)
        entity_id = f"{file_path}::module"
        identity = "\0".join(
            ("chunk-v1", repository_key, file_path, entity_id, "0")
        )
        return [
            CodeChunk(
                chunk_id=str(uuid5(NAMESPACE_URL, identity)),
                repository_id=repository_key,
                file_path=file_path,
                entity_id=entity_id,
                entity_name=Path(file_path).name,
                entity_type="file",
                language="python",
                start_line=1,
                end_line=max(1, len(text.splitlines())),
                chunk_index=0,
                content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                file_revision=file_revision,
                text=text,
            )
        ]


class RecordingEmbeddingProvider:
    def __init__(self, fail_once_on=None):
        self.fail_once_on = fail_once_on
        self.failed = False
        self.calls = []

    def embed_texts(self, texts):
        for text in texts:
            file_path = text.splitlines()[0].removeprefix("File: ").split(" | ", 1)[0]
            self.calls.append(file_path)
            if file_path == self.fail_once_on and not self.failed:
                self.failed = True
                raise TransientEmbeddingError("temporary TEI timeout")
        return [[1.0, 0.0] for _ in texts]


def _make_revision_service(repo_url, file_paths, provider, vector_store):
    summaries = {path: SimpleNamespace(path=path) for path in file_paths}
    indexer = SemanticIndexer(provider, vector_store, batch_size=4)
    return RepositoryIndexingService(
        FakeScanner(file_paths),
        FakeRegistry(summaries),
        RevisionChunker(),
        indexer,
        vector_store,
        max_file_bytes=100_000,
    )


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


def test_retry_resumes_completed_files_and_counts_reused_progress(tmp_path: Path):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "a.py").write_text("def a(): return 1\n", encoding="utf-8")
    (source_dir / "b.py").write_text("def b(): return 2\n", encoding="utf-8")
    repo_url = "https://example.test/repo.git"
    file_paths = ["src/a.py", "src/b.py"]

    client = QdrantClient(":memory:")
    store = QdrantVectorStore(
        client=client,
        collection_name="repository_resume_test",
        vector_size=2,
    )
    try:
        store.ensure_collection()
        provider = RecordingEmbeddingProvider(fail_once_on="src/b.py")
        service = _make_revision_service(
            repo_url, file_paths, provider, store
        )
        first_attempt_progress = []

        with pytest.raises(TransientEmbeddingError):
            service.index_repository(
                tmp_path, repo_url, progress_callback=first_attempt_progress.append
            )
        assert first_attempt_progress[-1]["files_indexed"] == 1

        retry_progress = []
        result = service.index_repository(
            tmp_path, repo_url, progress_callback=retry_progress.append
        )

        assert result["status"] == "complete"
        assert result["files_indexed"] == 2
        assert result["chunks_indexed"] == 2
        assert provider.calls == ["src/a.py", "src/b.py", "src/b.py"]
        assert retry_progress[0]["files_indexed"] == 0
        assert retry_progress[-1] == {
            "files_scanned": 2,
            "files_indexed": 2,
            "chunks_indexed": 2,
            "failed_files": 0,
        }
    finally:
        client.close()


def test_changed_file_revision_is_reembedded_and_replaces_qdrant_payload(tmp_path: Path):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    file_path = source_dir / "main.py"
    file_path.write_text("def run(): return 1\n", encoding="utf-8")
    repo_url = "https://example.test/changed-repo.git"
    repository_key = repository_id(repo_url)
    client = QdrantClient(":memory:")
    store = QdrantVectorStore(
        client=client,
        collection_name="repository_revision_test",
        vector_size=2,
    )
    try:
        store.ensure_collection()
        provider = RecordingEmbeddingProvider()
        service = _make_revision_service(
            repo_url, ["src/main.py"], provider, store
        )
        service.index_repository(tmp_path, repo_url)

        file_path.write_text("def run(): return 2\n", encoding="utf-8")
        result = service.index_repository(tmp_path, repo_url)

        expected_chunk = RevisionChunker().chunk_source_file(
            repo_url, tmp_path, SimpleNamespace(path="src/main.py")
        )[0]
        stored = client.retrieve(
            collection_name=store.collection_name,
            ids=[expected_chunk.chunk_id],
            with_payload=True,
            with_vectors=False,
        )
        assert result["status"] == "complete"
        assert provider.calls == ["src/main.py", "src/main.py"]
        assert len(stored) == 1
        assert stored[0].payload["repository_id"] == repository_key
        assert stored[0].payload["file_revision"] == expected_chunk.file_revision
        assert stored[0].payload["content_hash"] == expected_chunk.content_hash
    finally:
        client.close()