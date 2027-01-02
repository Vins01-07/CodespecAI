"""
Repository ingestion routes.

POST /repos/ingest/git   — dispatch git ingestion Celery task
POST /repos/ingest/zip   — upload + dispatch zip ingestion Celery task
GET  /repos/task/{id}    — poll durable + live Celery task status
GET  /repos/             — list all ingested repositories
"""
from __future__ import annotations

import hashlib
import logging
import shutil
import uuid
from pathlib import Path
from typing import Any

from celery.result import AsyncResult
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status

from app.api.deps import get_graph_builder, get_task_history_repository
from app.config import settings
from app.core.graph.builder import GraphBuilder
from app.core.indexing.workspace import resolve_repository_workspace
from app.core.ingestion.security import sanitize_repo_name, validate_git_url
from app.core.ingestion.zip_handler import canonical_zip_repo_url
from app.core.task_history import (
    TaskHistoryRepository,
    TaskStatusUnavailable,
    TaskRunRecord,
)
from app.models.repository import (
    IngestTaskResponse,
    RepoIndexRequest,
    RepoIngestRequest,
    TaskStatusResponse,
)
from app.workers.celery_app import celery_app
from app.workers.tasks import index_repository_task, ingest_git_repo, ingest_zip_repo

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/repos", tags=["repositories"])


def _read_redis_task_state(task_id: str) -> dict[str, Any]:
    """Read live task state from Celery's Redis result backend."""
    result = AsyncResult(task_id, app=celery_app)
    task_status = result.status
    state: dict[str, Any] = {"status": task_status}
    if result.successful():
        state["result"] = result.result
    elif result.failed():
        error_value = result.result
        state["error"] = (
            (str(error_value) or type(error_value).__name__)
            if error_value is not None
            else "Task failed"
        )
    return state


@router.post(
    "/index",
    response_model=IngestTaskResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Schedule semantic indexing for an ingested repository",
)
async def index_repository(
    body: RepoIndexRequest,
    builder: GraphBuilder = Depends(get_graph_builder),
    history_repo: TaskHistoryRepository = Depends(get_task_history_repository),
) -> IngestTaskResponse:
    try:
        known_repository = any(
            repository.get("url") == body.repo_url
            for repository in builder.list_repositories()
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Repository catalog is temporarily unavailable",
        ) from exc
    if not known_repository:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Repository is not present in the graph",
        )

    repository_root = resolve_repository_workspace(
        body.repo_url, Path(settings.REPO_WORKSPACE_DIR)
    )
    if repository_root is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Repository workspace was not found",
        )
    try:
        task = index_repository_task.delay(str(repository_root), body.repo_url)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Indexing task queue is unavailable",
        ) from exc
    history_repo.record_submitted(
        task.id,
        "codespec.index_repository",
        repo_url=body.repo_url,
    )
    return IngestTaskResponse(task_id=task.id, status="PENDING")


@router.post(
    "/ingest/git",
    response_model=IngestTaskResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ingest a git repository",
)
async def ingest_git(
    body: RepoIngestRequest,
    history_repo: TaskHistoryRepository = Depends(get_task_history_repository),
) -> IngestTaskResponse:
    """
    Dispatch an asynchronous Celery task to clone and parse a git repository.

    Returns the task ID immediately. Poll `/repos/task/{task_id}` for status.
    """
    try:
        validated_url = validate_git_url(
            body.repo_url,
            allow_local=settings.ALLOW_LOCAL_GIT_REPOS,
            allow_private_hosts=settings.ALLOW_PRIVATE_GIT_HOSTS,
            resolve_dns=not settings.ALLOW_LOCAL_GIT_REPOS,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    task = ingest_git_repo.delay(validated_url, body.branch or "main")
    history_repo.record_submitted(
        task.id,
        "codespec.ingest_git_repo",
        repo_url=validated_url,
    )
    return IngestTaskResponse(task_id=task.id, status="PENDING")


@router.post(
    "/ingest/zip",
    response_model=IngestTaskResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ingest a ZIP archive upload",
)
async def ingest_zip(
    repo_name: str,
    file: UploadFile = File(..., description="ZIP archive of the repository"),
    history_repo: TaskHistoryRepository = Depends(get_task_history_repository),
) -> IngestTaskResponse:
    """
    Upload a ZIP archive and dispatch an async Celery task to parse it.

    The archive is saved to the workspace directory before the task is dispatched.
    """
    try:
        safe_repo_name = sanitize_repo_name(repo_name)
    except ValueError as exc:
        await file.close()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    workspace = Path(settings.REPO_WORKSPACE_DIR).resolve()
    workspace.mkdir(parents=True, exist_ok=True)

    # Save upload to a unique temp path with streaming size enforcement
    unique_name = f"{safe_repo_name}_{uuid.uuid4().hex}.zip"
    zip_path = (workspace / unique_name).resolve()
    if not zip_path.is_relative_to(workspace):
        await file.close()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid repository upload destination.",
        )

    max_bytes = settings.MAX_ZIP_UPLOAD_BYTES
    bytes_written = 0
    chunk_size = 64 * 1024
    hasher = hashlib.sha256()
    try:
        with zip_path.open("wb") as fp:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=f"ZIP upload exceeds maximum allowed size of {max_bytes} bytes.",
                    )
                hasher.update(chunk)
                fp.write(chunk)
    except Exception:
        zip_path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    canonical_repo_url = canonical_zip_repo_url(safe_repo_name, hasher.hexdigest())
    try:
        task = ingest_zip_repo.delay(str(zip_path), safe_repo_name, canonical_repo_url)
        history_repo.record_submitted(
            task.id,
            "codespec.ingest_zip_repo",
            repo_url=canonical_repo_url,
        )
    except Exception:
        zip_path.unlink(missing_ok=True)
        raise
    return IngestTaskResponse(task_id=task.id, status="PENDING")


@router.get(
    "/task/{task_id}",
    response_model=TaskStatusResponse,
    summary="Poll ingestion task status",
)
async def get_task_status(
    task_id: str,
    history_repo: TaskHistoryRepository = Depends(get_task_history_repository),
) -> TaskStatusResponse:
    """
    Poll the status of a Celery ingestion or indexing task.

    Checks durable Neo4j task history first and reconciles with live Redis
    Celery state so task history remains queryable after Redis expiration.
    """
    try:
        return history_repo.resolve_status(task_id, _read_redis_task_state)
    except TaskStatusUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Task status storage and Celery backend are temporarily unavailable",
        ) from exc


@router.get(
    "/",
    summary="List all ingested repositories",
)
async def list_repos(
    builder: GraphBuilder = Depends(get_graph_builder),
    history_repo: TaskHistoryRepository = Depends(get_task_history_repository),
) -> list[dict]:
    """Return repository metadata and durable graph/index task status."""
    try:
        repositories = builder.list_repositories()
    except Exception as exc:
        logger.exception("Failed to list repositories from Neo4j")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Repository catalog is temporarily unavailable",
        ) from exc

    try:
        task_records = history_repo.list_repository_pipeline_tasks()
    except Exception as exc:
        logger.exception("Failed to list repository pipeline task status")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Repository task status is temporarily unavailable",
        ) from exc

    tasks_by_repo: dict[str, list[TaskRunRecord]] = {}
    for task_record in task_records:
        if task_record.repo_url:
            tasks_by_repo.setdefault(task_record.repo_url, []).append(task_record)

    repositories_by_url = {
        repository["url"]: repository
        for repository in repositories
        if repository.get("url")
    }
    for repo_url, repo_tasks in tasks_by_repo.items():
        repository = repositories_by_url.get(repo_url)
        repository_was_registered = repository is not None
        if repository is None:
            repository_name = repo_url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
            repository = {
                "url": repo_url,
                "name": repository_name or repo_url,
                "branch": "main",
                "file_count": 0,
            }
            repositories.append(repository)
            repositories_by_url[repo_url] = repository

        graph_task = next(
            (
                task
                for task in repo_tasks
                if task.task_name in {"codespec.ingest_git_repo", "codespec.ingest_zip_repo"}
            ),
            None,
        )
        semantic_task_id = (
            graph_task.result.get("semantic_index_task_id")
            if graph_task and isinstance(graph_task.result, dict)
            else None
        )
        semantic_enqueue_error = (
            graph_task.result.get("semantic_index_error")
            if graph_task and isinstance(graph_task.result, dict)
            else None
        )
        semantic_tasks = [
            task
            for task in repo_tasks
            if task.task_name == "codespec.index_repository"
        ]
        semantic_task = next(
            (task for task in semantic_tasks if task.task_id == semantic_task_id),
            None,
        )
        if semantic_task and semantic_tasks:
            latest_semantic_task = semantic_tasks[0]
            if repo_tasks.index(latest_semantic_task) < repo_tasks.index(semantic_task):
                semantic_task = latest_semantic_task
                semantic_task_id = latest_semantic_task.task_id
        elif semantic_task_id is None:
            semantic_task = next(
                (
                    task
                    for task in semantic_tasks
                    if task.created_at
                    and (
                        graph_task is None
                        or not graph_task.created_at
                        or task.created_at >= graph_task.created_at
                    )
                ),
                None,
            )

        def resolve_task_status(task_id: str) -> TaskStatusResponse:
            try:
                return history_repo.resolve_status(task_id, _read_redis_task_state)
            except TaskStatusUnavailable as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Repository task status is temporarily unavailable",
                ) from exc

        graph_status = resolve_task_status(graph_task.task_id) if graph_task else None
        if semantic_task_id:
            semantic_status = resolve_task_status(str(semantic_task_id))
        elif semantic_task:
            semantic_task_id = semantic_task.task_id
            semantic_status = resolve_task_status(semantic_task.task_id)
        else:
            semantic_status = None

        def task_summary(task_status: TaskStatusResponse | None) -> dict | None:
            if task_status is None:
                return None
            return {
                "task_id": task_status.task_id,
                "task_name": task_status.task_name,
                "status": task_status.status,
                "error": task_status.error,
                "retry_count": task_status.retry_count,
                "files_scanned": task_status.files_scanned,
                "files_indexed": task_status.files_indexed,
                "chunks_indexed": task_status.chunks_indexed,
                "failed_files": task_status.failed_files,
                "result_status": (
                    task_status.result.get("status")
                    if isinstance(task_status.result, dict)
                    else None
                ),
            }

        repository["pipeline"] = {
            "graph": task_summary(graph_status)
            or ({"status": "SUCCESS"} if repository_was_registered else None),
            "semantic": task_summary(semantic_status),
            "semantic_task_id": semantic_task_id,
            "semantic_error": semantic_enqueue_error,
        }
    return repositories
