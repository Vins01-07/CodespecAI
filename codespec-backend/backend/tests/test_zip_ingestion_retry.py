"""Regression tests for temporary ZIP cleanup across ingest_zip_repo retries and failures."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from celery.exceptions import Retry

from app.workers import tasks


def _write_valid_zip(path: Path) -> Path:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pkg/app.py", "def hello():\n    return 'hi'\n")
    path.write_bytes(buf.getvalue())
    return path


def _configure_zip_task_env(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(tasks.settings, "REPO_WORKSPACE_DIR", str(tmp_path / "workspace"))
    history = MagicMock()
    monkeypatch.setattr(tasks, "_task_history", history)
    return history


def test_successful_zip_ingestion_deletes_temp_zip(monkeypatch, tmp_path: Path):
    history = _configure_zip_task_env(monkeypatch, tmp_path)
    zip_path = _write_valid_zip(tmp_path / "sample.zip")
    monkeypatch.setattr(
        tasks,
        "_run_pipeline",
        lambda **kwargs: {
            "repo_url": kwargs["repo_url"],
            "repo_name": kwargs["repo_name"],
            "branch": kwargs["branch"],
            "files_scanned": 1,
            "files_parsed": 1,
            "semantic_index_task_id": "idx-1",
        },
    )

    result = tasks.ingest_zip_repo.apply(args=[str(zip_path), "sample"])

    assert result.status == "SUCCESS"
    assert not zip_path.exists()
    history.record_success.assert_called_once()


def test_transient_pipeline_failure_preserves_zip_and_succeeds_on_retry(
    monkeypatch, tmp_path: Path
):
    history = _configure_zip_task_env(monkeypatch, tmp_path)
    zip_path = _write_valid_zip(tmp_path / "retry_repo.zip")
    attempts = {"count": 0}

    def flaky_pipeline(**kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise ConnectionError("Neo4j temporarily unavailable")
        return {
            "repo_url": kwargs["repo_url"],
            "repo_name": kwargs["repo_name"],
            "branch": kwargs["branch"],
            "files_scanned": 1,
            "files_parsed": 1,
            "semantic_index_task_id": "idx-retry",
        }

    monkeypatch.setattr(tasks, "_run_pipeline", flaky_pipeline)

    # Attempt 1: transient error schedules Retry and preserves the temp ZIP
    task = tasks.ingest_zip_repo
    task.push_request(id="zip-retry-task", retries=0)
    try:
        with pytest.raises(Retry):
            monkeypatch.setattr(
                task,
                "retry",
                lambda exc=None, **kw: (_ for _ in ()).throw(Retry("retrying", exc=exc)),
            )
            task.run(str(zip_path), "retry_repo")
    finally:
        task.pop_request()

    assert attempts["count"] == 1
    assert zip_path.exists(), "Temporary ZIP must remain on disk while retry is scheduled"
    history.record_retry.assert_called_once()

    # Attempt 2 (retry): reads the preserved ZIP, completes pipeline, and deletes temp ZIP
    task.push_request(id="zip-retry-task", retries=1)
    try:
        res = task.run(str(zip_path), "retry_repo")
    finally:
        task.pop_request()

    assert attempts["count"] == 2
    assert res["semantic_index_task_id"] == "idx-retry"
    assert not zip_path.exists(), "Temporary ZIP must be removed after retry succeeds"
    history.record_success.assert_called_once()


def test_terminal_failure_after_exhausted_retries_cleans_up_temp_zip(
    monkeypatch, tmp_path: Path
):
    history = _configure_zip_task_env(monkeypatch, tmp_path)
    zip_path = _write_valid_zip(tmp_path / "fail_repo.zip")
    monkeypatch.setattr(
        tasks,
        "_run_pipeline",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("Neo4j permanently down")),
    )

    task = tasks.ingest_zip_repo
    task.push_request(id="zip-fail-task", retries=task.max_retries)
    try:
        with pytest.raises(RuntimeError, match="Neo4j permanently down"):
            task.run(str(zip_path), "fail_repo")
    finally:
        task.pop_request()

    assert not zip_path.exists(), "Temporary ZIP must be removed on terminal failure"
    history.record_failure.assert_called_once()


def test_non_retryable_value_error_cleans_up_temp_zip(monkeypatch, tmp_path: Path):
    history = _configure_zip_task_env(monkeypatch, tmp_path)
    zip_path = _write_valid_zip(tmp_path / "empty_repo.zip")
    monkeypatch.setattr(
        tasks,
        "_run_pipeline",
        lambda **kwargs: (_ for _ in ()).throw(ValueError("No supported source files found")),
    )

    task = tasks.ingest_zip_repo
    task.push_request(id="zip-value-err-task", retries=0)
    try:
        with pytest.raises(ValueError, match="No supported source files found"):
            task.run(str(zip_path), "empty_repo")
    finally:
        task.pop_request()

    assert not zip_path.exists()
    history.record_failure.assert_called_once()


def test_canonical_zip_repo_url_handles_case_insensitive_suffix_and_digests(tmp_path: Path):
    import hashlib
    from app.core.ingestion.zip_handler import ZipHandler, canonical_zip_repo_url

    buf_a = io.BytesIO()
    with zipfile.ZipFile(buf_a, "w") as zf:
        zf.writestr("a.py", "x = 1\n")
    bytes_a = buf_a.getvalue()
    sha_a = hashlib.sha256(bytes_a).hexdigest()

    buf_b = io.BytesIO()
    with zipfile.ZipFile(buf_b, "w") as zf:
        zf.writestr("a.py", "x = 2\n")
    bytes_b = buf_b.getvalue()
    sha_b = hashlib.sha256(bytes_b).hexdigest()

    url_plain = canonical_zip_repo_url("sample", sha_a)
    url_lower = canonical_zip_repo_url("sample.zip", sha_a)
    url_upper = canonical_zip_repo_url("sample.ZIP", sha_a)
    url_diff = canonical_zip_repo_url("sample", sha_b)

    assert url_plain == url_lower == url_upper == f"zip://sample_{sha_a[:12]}"
    assert url_diff != url_plain

    handler = ZipHandler(workspace=tmp_path / "ws")
    _, extracted_lower = handler.extract(bytes_a, filename="sample.zip")
    _, extracted_upper = handler.extract(bytes_a, filename="sample.ZIP")
    _, extracted_dup = handler.extract(bytes_a, filename="sample")
    assert extracted_lower == extracted_upper == extracted_dup == url_plain


def test_upload_route_records_canonical_url_and_passes_to_celery(monkeypatch, tmp_path: Path):
    import hashlib
    from fastapi.testclient import TestClient
    from app.api.deps import get_task_history_repository
    from app.api.routes import repos as repos_routes
    from app.core.ingestion.zip_handler import canonical_zip_repo_url
    from app.main import app

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pkg/main.py", "def run(): pass\n")
    payload = buf.getvalue()
    expected_url = canonical_zip_repo_url("myrepo.ZIP", hashlib.sha256(payload).hexdigest())

    dispatched = []
    history = MagicMock()

    def fake_delay(zip_path, repo_name, repo_url=None):
        dispatched.append((zip_path, repo_name, repo_url))
        return SimpleNamespace(id="zip-task-123")

    monkeypatch.setattr(repos_routes.settings, "REPO_WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(
        repos_routes,
        "ingest_zip_repo",
        SimpleNamespace(delay=fake_delay),
    )
    app.dependency_overrides[get_task_history_repository] = lambda: history

    client = TestClient(app)
    try:
        resp = client.post(
            "/api/v1/repos/ingest/zip",
            params={"repo_name": "myrepo.ZIP"},
            files={"file": ("myrepo.ZIP", payload, "application/zip")},
        )
        assert resp.status_code == 202
        assert resp.json()["task_id"] == "zip-task-123"
        assert len(dispatched) == 1
        assert dispatched[0][1] == "myrepo.ZIP"
        assert dispatched[0][2] == expected_url
        history.record_submitted.assert_called_once_with(
            "zip-task-123",
            "codespec.ingest_zip_repo",
            repo_url=expected_url,
        )

        # Identical re-upload produces the exact same canonical URL
        resp2 = client.post(
            "/api/v1/repos/ingest/zip",
            params={"repo_name": "myrepo.ZIP"},
            files={"file": ("myrepo.ZIP", payload, "application/zip")},
        )
        assert resp2.status_code == 202
        assert dispatched[1][2] == expected_url
    finally:
        client.close()
        app.dependency_overrides.clear()


def test_ingest_zip_repo_retains_canonical_url_across_lifecycle_and_pre_extraction_failure(
    monkeypatch, tmp_path: Path
):
    import hashlib
    from app.core.ingestion.zip_handler import canonical_zip_repo_url

    history = _configure_zip_task_env(monkeypatch, tmp_path)
    zip_path = _write_valid_zip(tmp_path / "consistent.zip")
    expected_url = canonical_zip_repo_url(
        "consistent.ZIP", hashlib.sha256(zip_path.read_bytes()).hexdigest()
    )

    seen_pipeline_urls = []

    def fake_pipeline(**kwargs):
        seen_pipeline_urls.append(kwargs["repo_url"])
        return {
            "repo_url": kwargs["repo_url"],
            "repo_name": kwargs["repo_name"],
            "branch": kwargs["branch"],
            "files_scanned": 1,
            "files_parsed": 1,
            "semantic_index_task_id": "idx-url",
        }

    monkeypatch.setattr(tasks, "_run_pipeline", fake_pipeline)

    task = tasks.ingest_zip_repo
    task.push_request(id="zip-url-ok", retries=0)
    try:
        res = task.run(str(zip_path), "consistent.ZIP", expected_url)
    finally:
        task.pop_request()

    assert res["repo_url"] == expected_url
    assert seen_pipeline_urls == [expected_url]
    assert history.record_started.call_args.kwargs["repo_url"] == expected_url
    assert history.record_success.call_args.kwargs["repo_url"] == expected_url
    assert not zip_path.exists()

    # Pre-extraction failure retains the canonical expected_url
    missing_zip = tmp_path / "missing.zip"
    pre_fail_url = canonical_zip_repo_url("missing", "a" * 64)
    history.reset_mock()
    task.push_request(id="zip-url-fail", retries=task.max_retries)
    try:
        with pytest.raises(FileNotFoundError):
            task.run(str(missing_zip), "missing", pre_fail_url)
    finally:
        task.pop_request()

    assert history.record_started.call_args.kwargs["repo_url"] == pre_fail_url
    assert history.record_failure.call_args.kwargs["repo_url"] == pre_fail_url


def test_ingest_zip_repo_rejects_mismatched_canonical_url_and_cleans_up(
    monkeypatch, tmp_path: Path
):
    history = _configure_zip_task_env(monkeypatch, tmp_path)
    zip_path = _write_valid_zip(tmp_path / "mismatch.zip")
    wrong_url = "zip://mismatch_000000000000"

    task = tasks.ingest_zip_repo
    task.push_request(id="zip-url-mismatch", retries=0)
    try:
        with pytest.raises(ValueError, match="does not match expected URL"):
            task.run(str(zip_path), "mismatch", wrong_url)
    finally:
        task.pop_request()

    assert not zip_path.exists()
    assert history.record_failure.call_args.kwargs["repo_url"] == wrong_url
