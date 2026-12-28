"""Security regression tests for ZIP and Git repository ingestion."""

from __future__ import annotations

import io
import socket
import stat
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_task_history_repository
from app.api.routes import repos as repos_route
from app.config import settings
from app.core.ingestion.git_fetcher import GitFetcher
from app.core.ingestion.security import sanitize_repo_name, validate_git_url
from app.core.ingestion.zip_handler import ZipHandler, _validate_archive_member
from app.main import app


def _make_zip_bytes(entries: list[tuple[str, bytes, int | None]]) -> bytes:
    """Create an in-memory ZIP archive from (name, content, optional_unix_mode) tuples."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            info.filename = name  # Preserve raw backslashes/null bytes as crafted by attacker
            info.compress_type = zipfile.ZIP_DEFLATED
            if mode is not None:
                info.external_attr = (mode & 0xFFFF) << 16
            zf.writestr(info, data)
    return buf.getvalue()


def test_zip_handler_extracts_valid_archive_and_cleans_temp_zip(tmp_path: Path):
    data = _make_zip_bytes(
        [
            ("app/main.py", b"def run():\n    return 1\n", None),
            ("README.md", b"# Demo\n", None),
        ]
    )
    handler = ZipHandler(workspace=tmp_path)
    dest, repo_id = handler.extract(data, "demo-repo.zip")

    assert dest.exists()
    assert (dest / "app" / "main.py").read_bytes() == b"def run():\n    return 1\n"
    assert not (dest / "upload.zip").exists()
    assert repo_id.startswith("zip://demo-repo_")


@pytest.mark.parametrize(
    "bad_entry_name",
    [
        "../escape.py",
        "subdir/../../escape.py",
        "/etc/passwd",
        "C:\\Windows\\System32\\cmd.exe",
    ],
)
def test_zip_handler_rejects_unsafe_paths_and_cleans_up(tmp_path: Path, bad_entry_name: str):
    data = _make_zip_bytes([(bad_entry_name, b"evil", None)])
    handler = ZipHandler(workspace=tmp_path)

    with pytest.raises(ValueError):
        handler.extract(data, "malicious")

    # Partial extraction directory and temp zip must be removed
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("raw_name", ["subdir\\nested.py", "bad\x00name.py"])
def test_validate_archive_member_rejects_backslashes_and_null_bytes(
    tmp_path: Path, raw_name: str
):
    info = zipfile.ZipInfo("placeholder")
    info.filename = raw_name
    with pytest.raises(ValueError):
        _validate_archive_member(info, tmp_path.resolve())


def test_zip_handler_rejects_symlinks_and_cleans_up(tmp_path: Path):
    data = _make_zip_bytes(
        [("link_to_secret", b"/etc/passwd", stat.S_IFLNK | 0o777)]
    )
    handler = ZipHandler(workspace=tmp_path)

    with pytest.raises(ValueError, match="symbolic link"):
        handler.extract(data, "symlink_repo")

    assert list(tmp_path.iterdir()) == []


def test_zip_handler_enforces_upload_size_limit(tmp_path: Path):
    data = _make_zip_bytes([("a.py", b"x = 1\n", None)])
    handler = ZipHandler(workspace=tmp_path, max_upload_bytes=len(data) - 1)

    with pytest.raises(ValueError, match="maximum allowed size"):
        handler.extract(data, "big_upload")

    assert list(tmp_path.iterdir()) == []


def test_zip_handler_enforces_extracted_size_limit(tmp_path: Path):
    # Highly compressible payload: small upload, large extracted size
    data = _make_zip_bytes([("bomb.py", b"a" * 50_000, None)])
    assert len(data) < 5_000
    handler = ZipHandler(
        workspace=tmp_path,
        max_upload_bytes=100_000,
        max_extracted_bytes=10_000,
    )

    with pytest.raises(ValueError, match="extracted size"):
        handler.extract(data, "bomb_repo")

    assert list(tmp_path.iterdir()) == []


def test_zip_handler_enforces_entry_count_limit(tmp_path: Path):
    entries = [(f"file_{i}.py", b"pass\n", None) for i in range(5)]
    data = _make_zip_bytes(entries)
    handler = ZipHandler(workspace=tmp_path, max_entries=3)

    with pytest.raises(ValueError, match="entry count"):
        handler.extract(data, "many_files")

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "bad_name",
    ["", "   ", "../evil", "a/b", "a\\b", ".hidden", "..", "repo:name", "bad\x00name", "a" * 101],
)
def test_sanitize_repo_name_rejects_invalid_names(bad_name: str):
    with pytest.raises(ValueError):
        sanitize_repo_name(bad_name)


@pytest.mark.parametrize("good_name", ["codespec", "my-repo_1", "repo.v2"])
def test_sanitize_repo_name_accepts_safe_names(good_name: str):
    assert sanitize_repo_name(good_name) == good_name


@pytest.mark.parametrize(
    "valid_url",
    [
        "https://github.com/org/repo.git",
        "http://example.com/org/repo.git",
        "ssh://git@github.com/org/repo.git",
        "git@github.com:org/repo.git",
    ],
)
def test_validate_git_url_accepts_supported_public_urls(valid_url: str):
    assert validate_git_url(valid_url) == valid_url


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "",
        "   ",
        "file:///etc/passwd",
        "FILE:///C:/Windows/win.ini",
        "ftp://github.com/org/repo.git",
        "git://github.com/org/repo.git",
        "ext::sh -c id",
        "--upload-pack=evil",
        "https://localhost/org/repo.git",
        "https://127.0.0.1/org/repo.git",
        "https://10.0.0.1/org/repo.git",
        "https://192.168.1.10/org/repo.git",
        "https://169.254.169.254/latest/meta-data/",
        "https://metadata.google.internal/org/repo.git",
        "https://service.local/org/repo.git",
        "git@127.0.0.1:org/repo.git",
        "git@localhost:org/repo.git",
        "/tmp/local-repo",
        "C:\\Users\\test\\repo",
        "https://github.com/org/repo.git\n",
    ],
)
def test_validate_git_url_rejects_unsafe_urls(unsafe_url: str):
    with pytest.raises(ValueError):
        validate_git_url(unsafe_url, allow_local=False, allow_private_hosts=False)


def test_validate_git_url_blocks_dns_resolved_private_ip(monkeypatch):
    def fake_getaddrinfo(host, port):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValueError, match="restricted address"):
        validate_git_url("https://internal-alias.example.com/org/repo.git", resolve_dns=True)


def test_git_fetcher_rejects_file_url_even_when_allow_local_true(tmp_path: Path):
    fetcher = GitFetcher(workspace=tmp_path, allow_local=True)
    with pytest.raises(ValueError, match="file://"):
        fetcher.fetch("file:///etc/passwd")


def test_api_ingest_zip_rejects_invalid_repo_name_and_oversized_upload(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "REPO_WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "MAX_ZIP_UPLOAD_BYTES", 20)
    mock_history = MagicMock()
    mock_delay = MagicMock(return_value=SimpleNamespace(id="task-zip-1"))
    monkeypatch.setattr(repos_route.ingest_zip_repo, "delay", mock_delay)

    app.dependency_overrides[get_task_history_repository] = lambda: mock_history
    try:
        client = TestClient(app)

        bad_name_resp = client.post(
            "/api/v1/repos/ingest/zip",
            params={"repo_name": "../escape"},
            files={"file": ("repo.zip", b"small", "application/zip")},
        )
        assert bad_name_resp.status_code == 400
        mock_delay.assert_not_called()

        big_resp = client.post(
            "/api/v1/repos/ingest/zip",
            params={"repo_name": "valid-repo"},
            files={"file": ("repo.zip", b"x" * 100, "application/zip")},
        )
        assert big_resp.status_code == 413
        mock_delay.assert_not_called()
        assert list(tmp_path.iterdir()) == []
    finally:
        app.dependency_overrides.clear()


def test_api_ingest_git_rejects_unsafe_url(monkeypatch):
    mock_history = MagicMock()
    mock_delay = MagicMock(return_value=SimpleNamespace(id="task-git-1"))
    monkeypatch.setattr(repos_route.ingest_git_repo, "delay", mock_delay)

    app.dependency_overrides[get_task_history_repository] = lambda: mock_history
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/repos/ingest/git",
            json={"repo_url": "file:///etc/passwd", "branch": "main"},
        )
        assert resp.status_code == 400
        mock_delay.assert_not_called()
    finally:
        app.dependency_overrides.clear()
