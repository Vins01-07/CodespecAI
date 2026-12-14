"""
Repository ingestion routes.

POST /repos/ingest/git   — dispatch git ingestion Celery task
POST /repos/ingest/zip   — upload + dispatch zip ingestion Celery task
GET  /repos/task/{id}    — poll durable + live Celery task status
GET  /repos/             — list all ingested repositories
"""
from __future__ import annotations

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
from app.core.task_history import TaskHistoryRepository, TaskStatusUnavailable
from app.models.repository import (
    IngestTaskResponse,
    RepoIndexRequest,
    RepoIngestRequest,
    TaskStatusResponse,
)
from app.workers.celery_app import celery_app
from app.workers.tasks import index_repository_task, ingest_git_repo, ingest_zip_repo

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
    task = ingest_git_repo.delay(body.repo_url, body.branch or "main")
    history_repo.record_submitted(
        task.id,
        "codespec.ingest_git_repo",
        repo_url=body.repo_url,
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
    workspace = Path(settings.REPO_WORKSPACE_DIR)
    workspace.mkdir(parents=True, exist_ok=True)

    # Save upload to a unique temp path
    unique_name = f"{repo_name}_{uuid.uuid4().hex}.zip"
    zip_path = workspace / unique_name
    try:
        with zip_path.open("wb") as fp:
            shutil.copyfileobj(file.file, fp)
    finally:
        await file.close()

    task = ingest_zip_repo.delay(str(zip_path), repo_name)
    history_repo.record_submitted(
        task.id,
        "codespec.ingest_zip_repo",
        repo_url=f"zip://{repo_name}",
    )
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
) -> list[dict]:
    """Return all repositories that have been successfully ingested into Neo4j."""
    try:
        return builder.list_repositories()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Neo4j query failed: {exc}",
        ) from exc
