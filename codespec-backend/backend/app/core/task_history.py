"""Durable Neo4j-backed task history repository and status reconciliation."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.config import settings
from app.core.graph.neo4j_client import get_session
from app.models.repository import TaskStatusResponse

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = ("PENDING", "STARTED", "RETRY")
_TERMINAL_STATUSES = ("SUCCESS", "FAILURE")


class TaskHistoryStorageError(RuntimeError):
    """Raised when persistent task history storage cannot be reached."""


class TaskStatusUnavailable(RuntimeError):
    """Raised when both persistent history and live Celery backend are unavailable."""


@dataclass(frozen=True)
class TaskRunRecord:
    task_id: str
    status: str
    task_name: str | None = None
    repo_url: str | None = None
    files_scanned: int = 0
    files_indexed: int = 0
    chunks_indexed: int = 0
    failed_files: int = 0
    retry_count: int = 0
    result: dict[str, Any] | None = None
    error: str | None = None
    interrupted: bool = False
    created_at: str | None = None
    started_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None
    last_heartbeat_at: str | None = None

    def to_response(self) -> TaskStatusResponse:
        failed_file_details = (
            self.result.get("failed_file_details")
            if self.status in {"SUCCESS", "FAILURE"} and isinstance(self.result, dict)
            else None
        )
        return TaskStatusResponse(
            task_id=self.task_id,
            status=self.status,
            result=(
                self.result
                if self.status in {"SUCCESS", "FAILURE"} and self.result is not None
                else None
            ),
            error=self.error if self.status in {"FAILURE", "RETRY"} else None,
            task_name=self.task_name,
            repo_url=self.repo_url,
            files_scanned=self.files_scanned,
            files_indexed=self.files_indexed,
            chunks_indexed=self.chunks_indexed,
            failed_files=self.failed_files,
            failed_file_details=failed_file_details if isinstance(failed_file_details, list) else None,
            retry_count=self.retry_count,
            created_at=self.created_at,
            started_at=self.started_at,
            updated_at=self.updated_at,
            completed_at=self.completed_at,
        )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_ts(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _extract_metrics(result: dict[str, Any] | None) -> tuple[int | None, int | None, int | None, int | None]:
    if not isinstance(result, dict):
        return None, None, None, None
    files_scanned = result.get("files_scanned")
    files_indexed = result.get("files_indexed")
    if files_indexed is None:
        files_indexed = result.get("files_parsed")
    if files_indexed is None:
        files_indexed = result.get("files")
    chunks_indexed = result.get("chunks_indexed")
    failed_files = result.get("failed_files")
    if failed_files is None and files_scanned is not None and files_indexed is not None:
        failed_files = max(0, int(files_scanned) - int(files_indexed))
    return (
        int(files_scanned) if files_scanned is not None else None,
        int(files_indexed) if files_indexed is not None else None,
        int(chunks_indexed) if chunks_indexed is not None else None,
        int(failed_files) if failed_files is not None else None,
    )


def _deserialize_result(raw_json: str | None) -> dict[str, Any] | None:
    if not raw_json:
        return None
    try:
        parsed = json.loads(raw_json)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except Exception:
        return None


class TaskHistoryRepository:
    """Neo4j-backed durable task execution history with safe state transitions."""

    def __init__(
        self,
        session_factory: Callable[[], Any] = get_session,
        clock: Callable[[], datetime] = _utc_now,
        stale_timeout_seconds: int = settings.TASK_STALE_TIMEOUT_SECONDS,
        pending_timeout_seconds: int = settings.TASK_PENDING_TIMEOUT_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock
        self.stale_timeout_seconds = stale_timeout_seconds
        self.pending_timeout_seconds = pending_timeout_seconds

    def record_submitted(
        self,
        task_id: str,
        task_name: str,
        repo_url: str | None = None,
        *,
        raise_on_error: bool = False,
    ) -> None:
        now = _format_ts(self._clock())
        query = """
            MERGE (t:TaskRun {task_id: $task_id})
            ON CREATE SET
                t.status = 'PENDING',
                t.task_name = $task_name,
                t.repository_url = $repo_url,
                t.files_scanned = 0,
                t.files_indexed = 0,
                t.chunks_indexed = 0,
                t.failed_files = 0,
                t.retry_count = 0,
                t.interrupted = false,
                t.created_at = $now,
                t.updated_at = $now,
                t.last_heartbeat_at = $now
            ON MATCH SET
                t.task_name = coalesce(t.task_name, $task_name),
                t.repository_url = coalesce(t.repository_url, $repo_url),
                t.created_at = coalesce(t.created_at, $now),
                t.updated_at = coalesce(t.updated_at, $now)
            WITH t
            OPTIONAL MATCH (r:Repository {url: $repo_url})
            FOREACH (_ IN CASE WHEN r IS NOT NULL THEN [1] ELSE [] END |
                MERGE (r)-[:HAS_TASK]->(t)
            )
        """
        self._execute_write(
            query,
            params={"task_id": task_id, "task_name": task_name, "repo_url": repo_url, "now": now},
            raise_on_error=raise_on_error,
        )

    def record_started(
        self,
        task_id: str,
        task_name: str,
        repo_url: str | None = None,
        retry_count: int | None = None,
        *,
        raise_on_error: bool = False,
    ) -> None:
        now = _format_ts(self._clock())
        query = """
            MERGE (t:TaskRun {task_id: $task_id})
            ON CREATE SET
                t.status = 'PENDING',
                t.task_name = $task_name,
                t.repository_url = $repo_url,
                t.files_scanned = 0,
                t.files_indexed = 0,
                t.chunks_indexed = 0,
                t.failed_files = 0,
                t.retry_count = coalesce($retry_count, 0),
                t.interrupted = false,
                t.created_at = $now,
                t.updated_at = $now,
                t.last_heartbeat_at = $now
            FOREACH (_ IN CASE
                WHEN coalesce(t.status, 'PENDING') IN ['PENDING', 'STARTED', 'RETRY']
                     AND NOT coalesce(t.interrupted, false)
                THEN [1] ELSE [] END |
                SET t.status = 'STARTED',
                    t.task_name = coalesce($task_name, t.task_name),
                    t.repository_url = coalesce($repo_url, t.repository_url),
                    t.started_at = coalesce(t.started_at, $now),
                    t.updated_at = $now,
                    t.last_heartbeat_at = $now,
                    t.error = null,
                    t.retry_count = CASE
                        WHEN $retry_count IS NOT NULL THEN $retry_count
                        ELSE coalesce(t.retry_count, 0)
                    END
            )
            WITH t
            OPTIONAL MATCH (r:Repository {url: coalesce($repo_url, t.repository_url)})
            FOREACH (_ IN CASE WHEN r IS NOT NULL THEN [1] ELSE [] END |
                MERGE (r)-[:HAS_TASK]->(t)
            )
        """
        self._execute_write(
            query,
            params={
                "task_id": task_id,
                "task_name": task_name,
                "repo_url": repo_url,
                "retry_count": retry_count,
                "now": now,
            },
            raise_on_error=raise_on_error,
        )

    def record_progress(
        self,
        task_id: str,
        *,
        repo_url: str | None = None,
        files_scanned: int | None = None,
        files_indexed: int | None = None,
        chunks_indexed: int | None = None,
        failed_files: int | None = None,
        raise_on_error: bool = False,
    ) -> None:
        now = _format_ts(self._clock())
        query = """
            MATCH (t:TaskRun {task_id: $task_id})
            WHERE coalesce(t.status, 'PENDING') IN ['PENDING', 'STARTED', 'RETRY']
              AND NOT coalesce(t.interrupted, false)
            SET t.repository_url = coalesce($repo_url, t.repository_url),
                t.files_scanned = coalesce($files_scanned, t.files_scanned, 0),
                t.files_indexed = coalesce($files_indexed, t.files_indexed, 0),
                t.chunks_indexed = coalesce($chunks_indexed, t.chunks_indexed, 0),
                t.failed_files = coalesce($failed_files, t.failed_files, 0),
                t.updated_at = $now,
                t.last_heartbeat_at = $now
        """
        self._execute_write(
            query,
            params={
                "task_id": task_id,
                "repo_url": repo_url,
                "files_scanned": files_scanned,
                "files_indexed": files_indexed,
                "chunks_indexed": chunks_indexed,
                "failed_files": failed_files,
                "now": now,
            },
            raise_on_error=raise_on_error,
        )

    def record_retry(
        self,
        task_id: str,
        error: str,
        retry_count: int,
        *,
        task_name: str | None = None,
        repo_url: str | None = None,
        raise_on_error: bool = False,
    ) -> None:
        now = _format_ts(self._clock())
        query = """
            MERGE (t:TaskRun {task_id: $task_id})
            ON CREATE SET
                t.status = 'RETRY',
                t.task_name = $task_name,
                t.repository_url = $repo_url,
                t.files_scanned = 0,
                t.files_indexed = 0,
                t.chunks_indexed = 0,
                t.failed_files = 0,
                t.retry_count = $retry_count,
                t.interrupted = false,
                t.created_at = $now,
                t.updated_at = $now,
                t.last_heartbeat_at = $now
            FOREACH (_ IN CASE
                WHEN coalesce(t.status, 'PENDING') IN ['PENDING', 'STARTED', 'RETRY']
                     AND NOT coalesce(t.interrupted, false)
                THEN [1] ELSE [] END |
                SET t.status = 'RETRY',
                    t.task_name = coalesce($task_name, t.task_name),
                    t.repository_url = coalesce($repo_url, t.repository_url),
                    t.error = $error,
                    t.retry_count = $retry_count,
                    t.updated_at = $now,
                    t.last_heartbeat_at = $now
            )
        """
        self._execute_write(
            query,
            params={
                "task_id": task_id,
                "task_name": task_name,
                "repo_url": repo_url,
                "error": error,
                "retry_count": retry_count,
                "now": now,
            },
            raise_on_error=raise_on_error,
        )

    def record_success(
        self,
        task_id: str,
        result: dict[str, Any],
        *,
        task_name: str | None = None,
        repo_url: str | None = None,
        raise_on_error: bool = False,
    ) -> None:
        now = _format_ts(self._clock())
        effective_repo_url = repo_url or (
            result.get("repo_url") if isinstance(result, dict) else None
        )
        files_scanned, files_indexed, chunks_indexed, failed_files = _extract_metrics(result)
        result_json = json.dumps(result, default=str) if result is not None else None
        query = """
            MERGE (t:TaskRun {task_id: $task_id})
            ON CREATE SET
                t.status = 'PENDING',
                t.task_name = $task_name,
                t.repository_url = $repo_url,
                t.files_scanned = 0,
                t.files_indexed = 0,
                t.chunks_indexed = 0,
                t.failed_files = 0,
                t.retry_count = 0,
                t.interrupted = false,
                t.created_at = $now,
                t.updated_at = $now,
                t.last_heartbeat_at = $now
            FOREACH (_ IN CASE
                WHEN coalesce(t.status, 'PENDING') <> 'FAILURE'
                     AND NOT coalesce(t.interrupted, false)
                THEN [1] ELSE [] END |
                SET t.status = 'SUCCESS',
                    t.task_name = coalesce($task_name, t.task_name),
                    t.repository_url = coalesce($repo_url, t.repository_url),
                    t.result_json = $result_json,
                    t.files_scanned = coalesce($files_scanned, t.files_scanned, 0),
                    t.files_indexed = coalesce($files_indexed, t.files_indexed, 0),
                    t.chunks_indexed = coalesce($chunks_indexed, t.chunks_indexed, 0),
                    t.failed_files = coalesce($failed_files, t.failed_files, 0),
                    t.error = null,
                    t.completed_at = coalesce(t.completed_at, $now),
                    t.updated_at = $now,
                    t.last_heartbeat_at = $now
            )
            WITH t
            OPTIONAL MATCH (r:Repository {url: coalesce($repo_url, t.repository_url)})
            FOREACH (_ IN CASE WHEN r IS NOT NULL THEN [1] ELSE [] END |
                MERGE (r)-[:HAS_TASK]->(t)
            )
        """
        self._execute_write(
            query,
            params={
                "task_id": task_id,
                "task_name": task_name,
                "repo_url": effective_repo_url,
                "result_json": result_json,
                "files_scanned": files_scanned,
                "files_indexed": files_indexed,
                "chunks_indexed": chunks_indexed,
                "failed_files": failed_files,
                "now": now,
            },
            raise_on_error=raise_on_error,
        )

    def record_failure(
        self,
        task_id: str,
        error: str,
        *,
        task_name: str | None = None,
        repo_url: str | None = None,
        result: dict[str, Any] | None = None,
        retry_count: int | None = None,
        interrupted: bool = False,
        raise_on_error: bool = False,
    ) -> None:
        now = _format_ts(self._clock())
        result_json = json.dumps(result, default=str) if result is not None else None
        files_scanned, files_indexed, chunks_indexed, failed_files = _extract_metrics(
            result
        )
        query = """
            MERGE (t:TaskRun {task_id: $task_id})
            ON CREATE SET
                t.status = 'PENDING',
                t.task_name = $task_name,
                t.repository_url = $repo_url,
                t.files_scanned = 0,
                t.files_indexed = 0,
                t.chunks_indexed = 0,
                t.failed_files = 0,
                t.retry_count = coalesce($retry_count, 0),
                t.interrupted = false,
                t.created_at = $now,
                t.updated_at = $now,
                t.last_heartbeat_at = $now
            FOREACH (_ IN CASE
                WHEN coalesce(t.status, 'PENDING') <> 'SUCCESS'
                THEN [1] ELSE [] END |
                SET t.status = 'FAILURE',
                    t.task_name = coalesce($task_name, t.task_name),
                    t.repository_url = coalesce($repo_url, t.repository_url),
                    t.error = $error,
                    t.result_json = coalesce($result_json, t.result_json),
                    t.files_scanned = coalesce($files_scanned, t.files_scanned, 0),
                    t.files_indexed = coalesce($files_indexed, t.files_indexed, 0),
                    t.chunks_indexed = coalesce($chunks_indexed, t.chunks_indexed, 0),
                    t.failed_files = coalesce($failed_files, t.failed_files, 0),
                    t.interrupted = CASE WHEN $interrupted THEN true ELSE coalesce(t.interrupted, false) END,
                    t.retry_count = CASE
                        WHEN $retry_count IS NOT NULL THEN $retry_count
                        ELSE coalesce(t.retry_count, 0)
                    END,
                    t.completed_at = coalesce(t.completed_at, $now),
                    t.updated_at = $now
            )
        """
        self._execute_write(
            query,
            params={
                "task_id": task_id,
                "task_name": task_name,
                "repo_url": repo_url,
                "error": error,
                "result_json": result_json,
                "files_scanned": files_scanned,
                "files_indexed": files_indexed,
                "chunks_indexed": chunks_indexed,
                "failed_files": failed_files,
                "retry_count": retry_count,
                "interrupted": interrupted,
                "now": now,
            },
            raise_on_error=raise_on_error,
        )

    def get_task(self, task_id: str) -> TaskRunRecord | None:
        query = """
            MATCH (t:TaskRun {task_id: $task_id})
            RETURN t.task_id AS task_id,
                   t.status AS status,
                   t.task_name AS task_name,
                   t.repository_url AS repo_url,
                   t.files_scanned AS files_scanned,
                   t.files_indexed AS files_indexed,
                   t.chunks_indexed AS chunks_indexed,
                   t.failed_files AS failed_files,
                   t.retry_count AS retry_count,
                   t.result_json AS result_json,
                   t.error AS error,
                   coalesce(t.interrupted, false) AS interrupted,
                   t.created_at AS created_at,
                   t.started_at AS started_at,
                   t.updated_at AS updated_at,
                   t.completed_at AS completed_at,
                   t.last_heartbeat_at AS last_heartbeat_at
        """
        try:
            with self._session_factory() as session:
                result = session.run(query, task_id=task_id)
                record = result.single() if hasattr(result, "single") else None
        except Exception as exc:
            logger.warning("TaskHistory read failed for %s (%s)", task_id, type(exc).__name__)
            raise TaskHistoryStorageError("Task history storage unavailable") from exc

        if record is None:
            return None
        return self._record_from_row(dict(record))

    def list_repository_pipeline_tasks(self) -> list[TaskRunRecord]:
        """Return durable ingestion and semantic-index task records, newest first."""
        query = """
            MATCH (t:TaskRun)
            WHERE t.repository_url IS NOT NULL
              AND t.task_name IN [
                  'codespec.ingest_git_repo',
                  'codespec.ingest_zip_repo',
                  'codespec.index_repository'
              ]
            RETURN t.task_id AS task_id,
                   t.status AS status,
                   t.task_name AS task_name,
                   t.repository_url AS repo_url,
                   t.files_scanned AS files_scanned,
                   t.files_indexed AS files_indexed,
                   t.chunks_indexed AS chunks_indexed,
                   t.failed_files AS failed_files,
                   t.retry_count AS retry_count,
                   t.result_json AS result_json,
                   t.error AS error,
                   coalesce(t.interrupted, false) AS interrupted,
                   t.created_at AS created_at,
                   t.started_at AS started_at,
                   t.updated_at AS updated_at,
                   t.completed_at AS completed_at,
                   t.last_heartbeat_at AS last_heartbeat_at
            ORDER BY t.repository_url, t.created_at DESC
        """
        try:
            with self._session_factory() as session:
                rows = session.run(query)
                return [self._record_from_row(dict(row)) for row in rows]
        except Exception as exc:
            logger.warning(
                "TaskHistory pipeline task listing failed (%s)", type(exc).__name__
            )
            raise TaskHistoryStorageError("Task history storage unavailable") from exc

    def mark_stale_if_expired(self, record: TaskRunRecord) -> TaskRunRecord:
        """Detect stalled active tasks and atomically transition them to FAILURE."""
        if record.status not in _ACTIVE_STATUSES:
            return record

        now = self._clock()
        if record.status == "PENDING":
            ref_ts = _parse_ts(record.updated_at) or _parse_ts(record.created_at)
            timeout = self.pending_timeout_seconds
            reason = "Task interrupted before execution started (stale timeout exceeded)"
        else:
            ref_ts = (
                _parse_ts(record.last_heartbeat_at)
                or _parse_ts(record.updated_at)
                or _parse_ts(record.started_at)
                or _parse_ts(record.created_at)
            )
            timeout = self.stale_timeout_seconds
            reason = "Task interrupted or worker stalled (heartbeat timeout exceeded)"

        if ref_ts is None or (now - ref_ts).total_seconds() <= timeout:
            return record

        now_iso = _format_ts(now)
        query = """
            MATCH (t:TaskRun {task_id: $task_id})
            WHERE t.status IN ['PENDING', 'STARTED', 'RETRY']
            SET t.status = 'FAILURE',
                t.interrupted = true,
                t.error = coalesce(t.error, $reason),
                t.completed_at = coalesce(t.completed_at, $now),
                t.updated_at = $now
            RETURN t.task_id AS task_id,
                   t.status AS status,
                   t.task_name AS task_name,
                   t.repository_url AS repo_url,
                   t.files_scanned AS files_scanned,
                   t.files_indexed AS files_indexed,
                   t.chunks_indexed AS chunks_indexed,
                   t.failed_files AS failed_files,
                   t.retry_count AS retry_count,
                   t.result_json AS result_json,
                   t.error AS error,
                   coalesce(t.interrupted, false) AS interrupted,
                   t.created_at AS created_at,
                   t.started_at AS started_at,
                   t.updated_at AS updated_at,
                   t.completed_at AS completed_at,
                   t.last_heartbeat_at AS last_heartbeat_at
        """
        try:
            with self._session_factory() as session:
                res = session.run(query, task_id=record.task_id, reason=reason, now=now_iso)
                row = res.single() if hasattr(res, "single") else None
                if row is not None:
                    return self._record_from_row(dict(row))
        except Exception as exc:
            logger.warning("Failed to persist stale state for %s (%s)", record.task_id, type(exc).__name__)
        # Refresh in case a worker finished concurrently just before our update
        try:
            latest = self.get_task(record.task_id)
            if latest is not None:
                return latest
        except TaskHistoryStorageError:
            pass
        return TaskRunRecord(
            task_id=record.task_id,
            status="FAILURE",
            task_name=record.task_name,
            repo_url=record.repo_url,
            files_scanned=record.files_scanned,
            files_indexed=record.files_indexed,
            chunks_indexed=record.chunks_indexed,
            failed_files=record.failed_files,
            retry_count=record.retry_count,
            result=None,
            error=record.error or reason,
            interrupted=True,
            created_at=record.created_at,
            started_at=record.started_at,
            updated_at=now_iso,
            completed_at=now_iso,
            last_heartbeat_at=record.last_heartbeat_at,
        )

    def resolve_status(
        self,
        task_id: str,
        redis_lookup: Callable[[str], dict[str, Any] | None],
    ) -> TaskStatusResponse:
        """Resolve task status from durable Neo4j history first, reconciling with Redis."""
        neo4j_record: TaskRunRecord | None = None
        neo4j_error: Exception | None = None
        try:
            neo4j_record = self.get_task(task_id)
        except TaskHistoryStorageError as exc:
            neo4j_error = exc

        if neo4j_record is not None and neo4j_record.status in _TERMINAL_STATUSES:
            return neo4j_record.to_response()

        redis_state: dict[str, Any] | None = None
        redis_error: Exception | None = None
        try:
            redis_state = redis_lookup(task_id)
        except Exception as exc:
            logger.warning("Redis task lookup failed for %s (%s)", task_id, type(exc).__name__)
            redis_error = exc

        if neo4j_error is not None and redis_error is not None:
            raise TaskStatusUnavailable("Both Neo4j task history and Redis backend are unavailable")

        redis_status = (redis_state or {}).get("status")
        if redis_status == "SUCCESS":
            result_payload = redis_state.get("result") if isinstance(redis_state, dict) else None
            if neo4j_error is None:
                self.record_success(
                    task_id,
                    result_payload if isinstance(result_payload, dict) else {"value": result_payload},
                    task_name=neo4j_record.task_name if neo4j_record else None,
                    repo_url=neo4j_record.repo_url if neo4j_record else None,
                )
                refreshed = self._safe_get_task(task_id)
                if refreshed is not None:
                    return refreshed.to_response()
            failed_file_details = (
                result_payload.get("failed_file_details")
                if isinstance(result_payload, dict)
                else None
            )
            return TaskStatusResponse(
                task_id=task_id,
                status="SUCCESS",
                result=result_payload if isinstance(result_payload, dict) else None,
                failed_file_details=(
                    failed_file_details if isinstance(failed_file_details, list) else None
                ),
            )

        if redis_status == "FAILURE":
            err_msg = (redis_state or {}).get("error") or "Task failed"
            if neo4j_error is None:
                self.record_failure(
                    task_id,
                    err_msg,
                    task_name=neo4j_record.task_name if neo4j_record else None,
                    repo_url=neo4j_record.repo_url if neo4j_record else None,
                )
                refreshed = self._safe_get_task(task_id)
                if refreshed is not None:
                    return refreshed.to_response()
            return TaskStatusResponse(task_id=task_id, status="FAILURE", error=err_msg)

        if neo4j_record is not None:
            if redis_status in ("STARTED", "RETRY") and neo4j_record.status == "PENDING":
                response = neo4j_record.to_response()
                response.status = redis_status
                return response
            checked = self.mark_stale_if_expired(neo4j_record)
            return checked.to_response()

        if redis_status in ("STARTED", "RETRY"):
            return TaskStatusResponse(task_id=task_id, status=redis_status)

        return TaskStatusResponse(task_id=task_id, status="PENDING")

    def _safe_get_task(self, task_id: str) -> TaskRunRecord | None:
        try:
            return self.get_task(task_id)
        except TaskHistoryStorageError:
            return None

    def _execute_write(
        self,
        query: str,
        *,
        params: dict[str, Any],
        raise_on_error: bool,
    ) -> None:
        try:
            with self._session_factory() as session:
                session.run(query, **params)
        except Exception as exc:
            logger.warning(
                "TaskHistory write failed for %s (%s)",
                params.get("task_id"),
                type(exc).__name__,
            )
            if raise_on_error:
                raise TaskHistoryStorageError("Task history write failed") from exc

    @staticmethod
    def _record_from_row(row: dict[str, Any]) -> TaskRunRecord:
        return TaskRunRecord(
            task_id=str(row["task_id"]),
            status=str(row.get("status") or "PENDING"),
            task_name=row.get("task_name"),
            repo_url=row.get("repo_url"),
            files_scanned=int(row.get("files_scanned") or 0),
            files_indexed=int(row.get("files_indexed") or 0),
            chunks_indexed=int(row.get("chunks_indexed") or 0),
            failed_files=int(row.get("failed_files") or 0),
            retry_count=int(row.get("retry_count") or 0),
            result=_deserialize_result(row.get("result_json")),
            error=row.get("error"),
            interrupted=bool(row.get("interrupted") or False),
            created_at=row.get("created_at"),
            started_at=row.get("started_at"),
            updated_at=row.get("updated_at"),
            completed_at=row.get("completed_at"),
            last_heartbeat_at=row.get("last_heartbeat_at"),
        )

