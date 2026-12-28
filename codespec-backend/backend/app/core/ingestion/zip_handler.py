import hashlib
import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

from app.config import settings
from app.core.ingestion.security import sanitize_repo_name

_COPY_CHUNK_BYTES = 64 * 1024


def canonical_zip_repo_url(repo_name: str, sha256_hex: str) -> str:
    """Return the canonical zip://<clean_name>_<sha256[:12]> repository URL."""
    raw_name = repo_name[:-4] if repo_name.lower().endswith(".zip") else repo_name
    clean_name = sanitize_repo_name(raw_name)
    return f"zip://{clean_name}_{sha256_hex[:12]}"


def _validate_archive_member(info: zipfile.ZipInfo, dest_root: Path) -> Path:
    """Validate a ZIP entry against Zip-Slip, absolute paths, and symlinks."""
    raw_name = info.filename
    if not raw_name or "\x00" in raw_name:
        raise ValueError("ZIP archive contains an invalid entry name.")

    # Reject POSIX symlinks (and special file types) stored in external_attr
    mode = info.external_attr >> 16
    file_type = stat.S_IFMT(mode)
    if file_type == stat.S_IFLNK:
        raise ValueError(f"ZIP archive contains a disallowed symbolic link: '{raw_name}'.")
    if file_type and file_type not in (stat.S_IFREG, stat.S_IFDIR):
        raise ValueError(f"ZIP archive contains a disallowed special file: '{raw_name}'.")

    # Reject backslashes, Windows drive paths, absolute paths, and traversal segments
    if "\\" in raw_name:
        raise ValueError(f"ZIP archive contains unsafe path separator in entry: '{raw_name}'.")
    if PureWindowsPath(raw_name).is_absolute() or PurePosixPath(raw_name).is_absolute():
        raise ValueError(f"ZIP archive contains an absolute path entry: '{raw_name}'.")

    parts = [part for part in PurePosixPath(raw_name).parts if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError(f"ZIP archive contains path traversal entry: '{raw_name}'.")
    if not parts:
        return dest_root

    target = (dest_root / Path(*parts)).resolve()
    if not target.is_relative_to(dest_root):
        raise ValueError(f"ZIP archive entry escapes extraction directory: '{raw_name}'.")
    return target


class ZipHandler:
    def __init__(
        self,
        workspace: Path | None = None,
        *,
        max_upload_bytes: int | None = None,
        max_extracted_bytes: int | None = None,
        max_entries: int | None = None,
    ):
        self.workspace = workspace or Path(settings.REPO_WORKSPACE_DIR)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.max_upload_bytes = (
            settings.MAX_ZIP_UPLOAD_BYTES if max_upload_bytes is None else max_upload_bytes
        )
        self.max_extracted_bytes = (
            settings.MAX_ZIP_EXTRACTED_BYTES
            if max_extracted_bytes is None
            else max_extracted_bytes
        )
        self.max_entries = settings.MAX_ZIP_ENTRIES if max_entries is None else max_entries

    def extract(self, zip_bytes: bytes, filename: str) -> tuple[Path, str]:
        if len(zip_bytes) > self.max_upload_bytes:
            raise ValueError(
                f"ZIP upload exceeds maximum allowed size of {self.max_upload_bytes} bytes."
            )

        raw_name = filename[:-4] if filename.lower().endswith(".zip") else filename
        clean_name = sanitize_repo_name(raw_name)

        sha256_hex = hashlib.sha256(zip_bytes).hexdigest()
        slug = sha256_hex[:12]
        dest = (self.workspace / f"{clean_name}_{slug}").resolve()
        workspace_root = self.workspace.resolve()
        if not dest.is_relative_to(workspace_root):
            raise ValueError("Invalid repository extraction destination.")

        dest.mkdir(parents=True, exist_ok=True)
        zip_temp_path = dest / "upload.zip"

        try:
            zip_temp_path.write_bytes(zip_bytes)
            with zipfile.ZipFile(zip_temp_path, "r") as zip_ref:
                infos = zip_ref.infolist()
                if len(infos) > self.max_entries:
                    raise ValueError(
                        f"ZIP archive exceeds maximum entry count of {self.max_entries}."
                    )

                declared_total = 0
                validated: list[tuple[zipfile.ZipInfo, Path]] = []
                for info in infos:
                    if info.file_size < 0:
                        raise ValueError(f"ZIP entry has invalid size: '{info.filename}'.")
                    declared_total += info.file_size
                    if declared_total > self.max_extracted_bytes:
                        raise ValueError(
                            f"ZIP extracted size exceeds maximum of {self.max_extracted_bytes} bytes."
                        )
                    target = _validate_archive_member(info, dest)
                    validated.append((info, target))

                extracted_bytes = 0
                for info, target in validated:
                    if target == dest:
                        continue
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zip_ref.open(info, "r") as src, target.open("wb") as dst:
                        while True:
                            chunk = src.read(_COPY_CHUNK_BYTES)
                            if not chunk:
                                break
                            extracted_bytes += len(chunk)
                            if extracted_bytes > self.max_extracted_bytes:
                                raise ValueError(
                                    "ZIP extracted content exceeds maximum allowed size "
                                    f"of {self.max_extracted_bytes} bytes."
                                )
                            dst.write(chunk)
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        finally:
            zip_temp_path.unlink(missing_ok=True)

        repo_identifier = canonical_zip_repo_url(filename, sha256_hex)
        return dest, repo_identifier