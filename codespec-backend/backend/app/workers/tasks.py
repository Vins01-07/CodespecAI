"""
Celery tasks for asynchronous repository ingestion.

Two entry-point tasks:
  ingest_git_repo  — clone/pull a git repository then parse + graph-build
  ingest_zip_repo  — unpack an uploaded zip then parse + graph-build

Both tasks share the _run_pipeline() helper which:
  1. Scans files via RepoScanner
  2. Parses each file via ParserRegistry
  3. Builds/updates the Neo4j graph via GraphBuilder
  4. Enqueues semantic indexing into Qdrant using TEI embeddings
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from celery.exceptions import MaxRetriesExceededError, Retry
import httpx
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.config import settings
from app.workers.celery_app import celery_app

from app.core.graph.builder import GraphBuilder
from app.core.ingestion.git_fetcher import GitFetcher
from app.core.ingestion.scanner import RepoScanner
from app.core.ingestion.zip_handler import ZipHandler
from app.core.parser.registry import ParserRegistry

from app.core.chunking.service import CodeChunker

from app.core.embeddings.service import (
    BGEM3EmbeddingProvider,
    DualModeEmbeddingProvider,
    EmbeddingError,
    TEIEmbeddingProvider,
    TransientEmbeddingError,
)

from app.core.indexing.service import RepositoryIndexingService
from app.core.indexing.lock import RedisRepositoryLock, RepositoryLockBusy
from app.core.retrieval.cache import RedisContextCache
from app.core.task_history import TaskHistoryRepository

from app.core.vectors.indexer import SemanticIndexer
from app.core.vectors.store import QdrantVectorStore
from app.core.vectors.store import VectorStoreError


logger = logging.getLogger(__name__)


def _is_retryable_index_error(error: Exception) -> bool:
    """Identify transient errors that are safe to retry."""

    transient_errors = (
        httpx.TransportError,
        RedisConnectionError,
        RedisTimeoutError,
        TimeoutError,
        ConnectionError,
        RepositoryLockBusy,
    )

    if isinstance(error, (TransientEmbeddingError, *transient_errors)):
        return True

    if isinstance(error, EmbeddingError) and isinstance(
        error.__cause__, transient_errors
    ):
        return True

    return isinstance(error, VectorStoreError) and isinstance(
        error.__cause__, transient_errors
    )


# Module-level singletons (created once per worker process)
_scanner = RepoScanner()
_registry = ParserRegistry()
_builder = GraphBuilder()
_task_history = TaskHistoryRepository()


def _task_error_message(exc: Exception) -> str:
    return str(exc) or type(exc).__name__


class _PartialIndexingError(RuntimeError):
    def __init__(self, result: dict):
        self.result = result
        failed_files = int(result.get("failed_files") or 0)
        files_scanned = int(result.get("files_scanned") or 0)
        super().__init__(
            f"Semantic indexing incomplete: {failed_files} of {files_scanned} files failed"
        )


def _record_retry_or_failure(
    task,
    exc: Exception,
    *,
    repo_url: str | None,
    retryable: bool,
) -> None:
    """Persist retry or terminal failure metadata before delegating to Celery."""
    task_id = getattr(task.request, "id", None)
    retry_count = int(getattr(task.request, "retries", 0) or 0)
    error_message = _task_error_message(exc)
    max_retries = int(getattr(task, "max_retries", 0) or 0)

    if retryable and retry_count < max_retries:
        if task_id:
            _task_history.record_retry(
                task_id,
                error_message,
                retry_count=retry_count + 1,
                task_name=task.name,
                repo_url=repo_url,
            )
        try:
            raise task.retry(exc=exc) from exc
        except MaxRetriesExceededError:
            pass

    if task_id:
        _task_history.record_failure(
            task_id,
            error_message,
            task_name=task.name,
            repo_url=repo_url,
            retry_count=retry_count,
        )
    raise exc


def _build_embedding_provider() -> DualModeEmbeddingProvider:
    """
    Construct the configured embedding provider.

    TEI is used when TEI_ENDPOINT is configured.
    Local BGE-M3 is retained as a fallback for dual mode.
    In TEI mode, failures are reported instead of falling back
    to the local model.
    """

    mode = settings.EMBEDDING_PROVIDER.lower()
    tei_provider = (
        TEIEmbeddingProvider(endpoint=settings.TEI_ENDPOINT)
        if settings.TEI_ENDPOINT
        else None
    )

    if mode == "tei":
        if tei_provider is None:
            raise RuntimeError(
                "EMBEDDING_PROVIDER is set to 'tei', "
                "but TEI_ENDPOINT is not configured."
            )
        local_provider = None
    elif mode == "local":
        local_provider = BGEM3EmbeddingProvider()
    else:  # dual mode
        local_provider = BGEM3EmbeddingProvider()

    return DualModeEmbeddingProvider(
        tei_provider=tei_provider,
        local_provider=local_provider,
        mode=mode,
    )


# ---------------------------------------------------------------------------
# Shared ingestion pipeline
# ---------------------------------------------------------------------------

def _run_pipeline(
    repo_dir: Path,
    repo_url: str,
    repo_name: str,
    branch: str = "main",
    task_id: str | None = None,
) -> dict:
    """Scan → parse → graph-build for a directory already on disk."""

    logger.info("Scanning repository: %s", repo_dir)

    file_paths = _scanner.scan(repo_dir)

    logger.info("Found %d source files", len(file_paths))

    if not file_paths:
        raise ValueError(
            f"No supported source files found in repository '{repo_name}' "
            f"(branch '{branch}'). Ingestion cannot proceed."
        )

    if task_id:
        _task_history.record_progress(
            task_id,
            repo_url=repo_url,
            files_scanned=len(file_paths),
        )

    logger.info("Parsing source files...")

    summaries = _registry.parse_files(
        file_paths,
        base_dir=repo_dir,
    )

    logger.info(
        "Parsed %d / %d files successfully",
        len(summaries),
        len(file_paths),
    )

    if not summaries:
        raise ValueError(
            f"Failed to parse any source files in repository '{repo_name}' "
            f"(branch '{branch}'). Ingestion cannot proceed."
        )

    if task_id:
        _task_history.record_progress(
            task_id,
            repo_url=repo_url,
            files_scanned=len(file_paths),
            files_indexed=len(summaries),
            failed_files=max(0, len(file_paths) - len(summaries)),
        )

    logger.info("Building Neo4j graph...")

    stats = _builder.ingest_full_repo(
        repo_url,
        repo_name,
        branch,
        summaries,
    )

    logger.info("Graph build complete: %s", stats)

    semantic_index_task_id = None
    semantic_index_error = None

    try:
        semantic_index_task_id = index_repository_task.delay(
            str(repo_dir),
            repo_url,
        ).id
        if semantic_index_task_id:
            _task_history.record_submitted(
                semantic_index_task_id,
                index_repository_task.name,
                repo_url=repo_url,
            )

        logger.info(
            "Semantic indexing task queued: %s",
            semantic_index_task_id,
        )

    except Exception as exc:
        logger.warning(
            "Could not enqueue semantic indexing: %s",
            _task_error_message(exc),
            exc_info=True,
        )
        semantic_index_error = _task_error_message(exc)

    return {
        "repo_url": repo_url,
        "repo_name": repo_name,
        "branch": branch,
        "files_scanned": len(file_paths),
        "files_parsed": len(summaries),
        "semantic_index_task_id": semantic_index_task_id,
        "semantic_index_error": semantic_index_error,
        **stats,
    }


# ---------------------------------------------------------------------------
# Git repository ingestion
# ---------------------------------------------------------------------------

@celery_app.task(
    bind=True,
    name="codespec.ingest_git_repo",
    max_retries=3,
    default_retry_delay=30,
)
def ingest_git_repo(self, repo_url: str, branch: str = "main") -> dict:
    """
    Clone or update a Git repository and execute the ingestion pipeline.
    """
    task_id = getattr(self.request, "id", None)
    retry_count = int(getattr(self.request, "retries", 0) or 0)
    if task_id:
        _task_history.record_started(
            task_id,
            self.name,
            repo_url=repo_url,
            retry_count=retry_count,
        )

    try:
        fetcher = GitFetcher(
            workspace=Path(settings.REPO_WORKSPACE_DIR)
        )

        repo_dir: Path = fetcher.fetch(
            repo_url,
            branch=branch,
        )

        repo_name = (
            repo_url.rstrip("/")
            .rsplit("/", 1)[-1]
            .removesuffix(".git")
        )

        result = _run_pipeline(
            repo_dir=repo_dir,
            repo_url=repo_url,
            repo_name=repo_name,
            branch=branch,
            task_id=task_id,
        )
        if task_id:
            _task_history.record_success(
                task_id,
                result,
                task_name=self.name,
                repo_url=repo_url,
            )
        return result

    except ValueError as exc:
        logger.error(
            "ingest_git_repo rejected: %s",
            exc,
        )
        if task_id:
            _task_history.record_failure(
                task_id,
                _task_error_message(exc),
                task_name=self.name,
                repo_url=repo_url,
                retry_count=retry_count,
            )
        raise

    except Exception as exc:
        logger.error(
            "ingest_git_repo failed: %s",
            exc,
            exc_info=True,
        )
        _record_retry_or_failure(self, exc, repo_url=repo_url, retryable=True)


# ---------------------------------------------------------------------------
# ZIP repository ingestion
# ---------------------------------------------------------------------------

@celery_app.task(
    bind=True,
    name="codespec.ingest_zip_repo",
    max_retries=2,
    default_retry_delay=10,
)
def ingest_zip_repo(self, zip_path: str, repo_name: str, repo_url: str | None = None) -> dict:
    """
    Extract an uploaded ZIP archive and execute the ingestion pipeline.
    """
    task_id = getattr(self.request, "id", None)
    retry_count = int(getattr(self.request, "retries", 0) or 0)
    expected_repo_url = repo_url
    effective_repo_url: str | None = expected_repo_url or f"zip://{repo_name}"
    if task_id:
        _task_history.record_started(
            task_id,
            self.name,
            repo_url=effective_repo_url,
            retry_count=retry_count,
        )

    zip_file = Path(zip_path)
    try:
        zip_bytes = zip_file.read_bytes()

        handler = ZipHandler(
            workspace=Path(settings.REPO_WORKSPACE_DIR)
        )

        repo_dir, extracted_repo_url = handler.extract(
            zip_bytes,
            filename=repo_name,
        )
        if expected_repo_url is not None and extracted_repo_url != expected_repo_url:
            raise ValueError(
                f"Extracted ZIP repository URL '{extracted_repo_url}' does not match "
                f"expected URL '{expected_repo_url}'."
            )
        effective_repo_url = extracted_repo_url

        result = _run_pipeline(
            repo_dir=repo_dir,
            repo_url=effective_repo_url,
            repo_name=repo_name,
            branch="local",
            task_id=task_id,
        )
        # Remove the temporary ZIP only after ingestion succeeds so retries can re-read it.
        zip_file.unlink(missing_ok=True)
        if task_id:
            _task_history.record_success(
                task_id,
                result,
                task_name=self.name,
                repo_url=effective_repo_url,
            )
        return result

    except ValueError as exc:
        zip_file.unlink(missing_ok=True)
        logger.error(
            "ingest_zip_repo rejected: %s",
            exc,
        )
        if task_id:
            _task_history.record_failure(
                task_id,
                _task_error_message(exc),
                task_name=self.name,
                repo_url=effective_repo_url,
                retry_count=retry_count,
            )
        raise

    except Exception as exc:
        logger.error(
            "ingest_zip_repo failed: %s",
            exc,
            exc_info=True,
        )
        try:
            _record_retry_or_failure(self, exc, repo_url=effective_repo_url, retryable=True)
        except Retry:
            # Keep the temporary ZIP on disk while Celery retries this task.
            raise
        except Exception:
            # Terminal failure (non-retryable or retries exhausted): clean up the temporary ZIP.
            zip_file.unlink(missing_ok=True)
            raise


# ---------------------------------------------------------------------------
# Semantic repository indexing
# ---------------------------------------------------------------------------

@celery_app.task(
    bind=True,
    name="codespec.index_repository",
    max_retries=3,
    default_retry_delay=30,
)
def index_repository_task(
    self,
    repo_dir: str,
    repo_url: str,
) -> dict:
    """
    Build or reconcile the repository's semantic Qdrant index.

    Uses the configured embedding provider:
      - tei: TEI server only
      - dual: TEI first, local BGE-M3 fallback
      - local: local BGE-M3 only
    """
    task_id = getattr(self.request, "id", None)
    retry_count = int(getattr(self.request, "retries", 0) or 0)
    if task_id:
        _task_history.record_started(
            task_id,
            self.name,
            repo_url=repo_url,
            retry_count=retry_count,
        )

    try:
        logger.info(
            "Starting semantic indexing for repository: %s",
            repo_url,
        )

        logger.info(
            "Embedding provider mode: %s",
            settings.EMBEDDING_PROVIDER,
        )

        logger.info(
            "TEI endpoint: %s",
            settings.TEI_ENDPOINT,
        )

        # 1. Initialize Qdrant
        vector_store = QdrantVectorStore()
        vector_store.ensure_collection()

        # 2. Initialize code chunker
        chunker = CodeChunker(
            max_chunk_chars=settings.INDEX_MAX_CHUNK_CHARS,
            overlap_lines=settings.INDEX_CHUNK_OVERLAP_LINES,
            min_chunk_chars=settings.INDEX_MIN_CHUNK_CHARS,
            max_file_bytes=settings.INDEX_MAX_FILE_BYTES,
        )

        # 3. Initialize configured embedding provider
        embedding_provider = _build_embedding_provider()

        # 4. Initialize Redis client and semantic indexer
        redis_client = Redis.from_url(settings.REDIS_URL)

        indexer = SemanticIndexer(
            embedding_provider,
            vector_store,
            batch_size=settings.INDEX_BATCH_SIZE,
        )

        # 5. Initialize repository indexing service
        context_cache = RedisContextCache(
            redis_url=settings.REDIS_URL,
            enabled=settings.REDIS_CACHE_ENABLED,
            ttl_seconds=settings.REDIS_CACHE_TTL_SECONDS,
            client=redis_client,
        )
        service = RepositoryIndexingService(
            scanner=RepoScanner(),
            parser_registry=ParserRegistry(),
            chunker=chunker,
            indexer=indexer,
            vector_store=vector_store,
            max_file_bytes=settings.INDEX_MAX_FILE_BYTES,
            repository_lock=RedisRepositoryLock(
                redis_client,
                timeout=settings.INDEX_LOCK_TIMEOUT_SECONDS,
                blocking_timeout=settings.INDEX_LOCK_WAIT_SECONDS,
            ),
            cache_invalidator=context_cache.invalidate_repository,
        )

        last_progress_at = 0.0

        def _on_progress(progress: dict[str, int]) -> None:
            nonlocal last_progress_at
            if not task_id:
                return
            now = time.monotonic()
            total = progress.get("files_scanned", 0)
            done = progress.get("files_indexed", 0) + progress.get("failed_files", 0)
            if done == 0 or done >= total or (now - last_progress_at) >= 1.0:
                last_progress_at = now
                _task_history.record_progress(
                    task_id,
                    repo_url=repo_url,
                    files_scanned=progress.get("files_scanned"),
                    files_indexed=progress.get("files_indexed"),
                    chunks_indexed=progress.get("chunks_indexed"),
                    failed_files=progress.get("failed_files"),
                )

        # 6. Execute semantic indexing
        result = service.index_repository(
            Path(repo_dir),
            repo_url,
            progress_callback=_on_progress if task_id else None,
        )
        if result.get("status") != "complete" or int(result.get("failed_files") or 0) > 0:
            raise _PartialIndexingError(result)

        if task_id:
            _task_history.record_success(
                task_id,
                result,
                task_name=self.name,
                repo_url=repo_url,
            )

        logger.info(
            "Semantic indexing completed successfully for %s",
            repo_url,
        )

        return result

    except _PartialIndexingError as exc:
        logger.warning("%s for %s", exc, repo_url)
        if task_id:
            _task_history.record_failure(
                task_id,
                str(exc),
                task_name=self.name,
                repo_url=repo_url,
                result=exc.result,
                retry_count=retry_count,
            )
        raise
    except Exception as exc:
        logger.error(
            "Semantic indexing failed (%s): %s",
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        _record_retry_or_failure(
            self,
            exc,
            repo_url=repo_url,
            retryable=_is_retryable_index_error(exc),
        )
