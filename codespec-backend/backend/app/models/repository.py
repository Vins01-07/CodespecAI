"""
Pydantic models for repository ingestion API requests and responses.
"""
from typing import Any, Optional
from pydantic import BaseModel, Field


class RepoIngestRequest(BaseModel):
    """Request body for git repository ingestion."""
    repo_url: str = Field(..., description="HTTPS or SSH clone URL of the repository")
    branch: Optional[str] = Field(None, description="Branch to check out (default: main)")


class RepoIndexRequest(BaseModel):
    """Request to re-index a repository already present in the workspace."""
    repo_url: str = Field(..., min_length=1, max_length=2048)


class IngestTaskResponse(BaseModel):
    """Immediate response when an ingestion task is dispatched."""
    task_id: str
    status: str
    message: Optional[str] = None


class TaskStatusResponse(BaseModel):
    """Polling response for an async ingestion or indexing task."""
    task_id: str
    status: str  # PENDING | STARTED | SUCCESS | FAILURE | RETRY
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    task_name: Optional[str] = None
    repo_url: Optional[str] = None
    files_scanned: Optional[int] = None
    files_indexed: Optional[int] = None
    chunks_indexed: Optional[int] = None
    failed_files: Optional[int] = None
    failed_file_details: Optional[list[dict[str, Any]]] = None
    retry_count: Optional[int] = None
    created_at: Optional[str] = None
    started_at: Optional[str] = None
    updated_at: Optional[str] = None
    completed_at: Optional[str] = None
