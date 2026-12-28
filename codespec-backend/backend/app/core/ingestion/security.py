"""Security validation helpers for repository ingestion (ZIP & Git)."""

from __future__ import annotations

import ipaddress
import re
import socket
from pathlib import Path
from urllib.parse import urlparse

_SAFE_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_SCP_SSH_RE = re.compile(
    r"^(?P<user>[A-Za-z0-9._-]+)@(?P<host>[A-Za-z0-9.-]+):(?P<path>[^\s]+)$"
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")

_ALLOWED_GIT_SCHEMES = frozenset({"https", "http", "ssh"})
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "metadata.google.internal"})
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal")


def sanitize_repo_name(repo_name: str) -> str:
    """Validate and return a filesystem-safe repository name."""
    if not isinstance(repo_name, str):
        raise ValueError("Repository name must be a string.")
    cleaned = repo_name.strip()
    if not cleaned:
        raise ValueError("Repository name cannot be empty.")
    if "\x00" in cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValueError("Repository name contains unsafe path characters.")
    if cleaned in {".", ".."} or not _SAFE_REPO_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            "Repository name may only contain letters, numbers, '.', '_', and '-' "
            "(1-100 chars, starting with an alphanumeric character)."
        )
    return cleaned


def _is_unsafe_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _validate_host(
    hostname: str,
    *,
    allow_private_hosts: bool,
    resolve_dns: bool,
) -> None:
    if not hostname or not hostname.strip():
        raise ValueError("Repository URL must include a valid hostname.")
    host = hostname.strip().strip("[]").rstrip(".").lower()
    if allow_private_hosts:
        return
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_SUFFIXES):
        raise ValueError(f"Repository host '{hostname}' is not allowed.")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_unsafe_ip(ip_obj):
            raise ValueError(f"Repository host '{hostname}' resolves to a restricted address.")
        return
    if resolve_dns:
        try:
            addr_info = socket.getaddrinfo(host, None)
        except socket.gaierror:
            return
        for entry in addr_info:
            sockaddr = entry[4]
            if not sockaddr:
                continue
            try:
                resolved_ip = ipaddress.ip_address(sockaddr[0])
            except ValueError:
                continue
            if _is_unsafe_ip(resolved_ip):
                raise ValueError(
                    f"Repository host '{hostname}' resolves to a restricted address."
                )


def validate_git_url(
    repo_url: str,
    *,
    allow_local: bool = False,
    allow_private_hosts: bool = False,
    resolve_dns: bool = False,
) -> str:
    """Validate a Git repository URL and block unsafe schemes/destinations."""
    if not isinstance(repo_url, str):
        raise ValueError("Repository URL must be a string.")
    if "\x00" in repo_url or any(ord(ch) < 32 for ch in repo_url):
        raise ValueError("Repository URL contains invalid control characters.")
    cleaned = repo_url.strip()
    if not cleaned:
        raise ValueError("Repository URL cannot be empty.")
    if cleaned.startswith("-"):
        raise ValueError("Repository URL cannot start with '-'.")

    # Explicit SCP-style SSH URL (e.g., git@github.com:org/repo.git)
    scp_match = _SCP_SSH_RE.fullmatch(cleaned)
    if scp_match and not _WINDOWS_DRIVE_RE.match(cleaned):
        host = scp_match.group("host")
        path = scp_match.group("path")
        if not path or path.startswith("-"):
            raise ValueError("Repository URL path is invalid.")
        _validate_host(
            host,
            allow_private_hosts=allow_private_hosts,
            resolve_dns=resolve_dns,
        )
        return cleaned

    # Local filesystem paths without a URL scheme (e.g., C:\repo or /path/to/repo)
    if _WINDOWS_DRIVE_RE.match(cleaned) or cleaned.startswith("/") or cleaned.startswith("./"):
        if not allow_local:
            raise ValueError("Local filesystem repository paths are not allowed.")
        local_path = Path(cleaned)
        if not local_path.exists():
            raise ValueError(f"Local repository path does not exist: '{cleaned}'.")
        return cleaned

    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if not scheme:
        raise ValueError("Repository URL must specify a supported scheme (https, http, or ssh).")
    if scheme == "file":
        raise ValueError("file:// repository URLs are not allowed.")
    if scheme not in _ALLOWED_GIT_SCHEMES:
        raise ValueError(
            f"Unsupported repository URL scheme '{scheme}'. Allowed: https, http, ssh."
        )
    if not parsed.hostname:
        raise ValueError("Repository URL must include a valid hostname.")
    if parsed.path.startswith("/-") or not parsed.path.strip("/"):
        raise ValueError("Repository URL must include a valid repository path.")

    _validate_host(
        parsed.hostname,
        allow_private_hosts=allow_private_hosts,
        resolve_dns=resolve_dns,
    )
    return cleaned
