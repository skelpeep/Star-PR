from __future__ import annotations

import io
import posixpath
import shutil
import tarfile
import tempfile
from pathlib import Path

from app.agents.steward import IsolatedWorkspace, WorkspaceSecurityError
from app.providers.base import GitProvider

DEFAULT_MAX_ARCHIVE_BYTES = 50 * 1024 * 1024  # 50 MiB uncompressed limit
DEFAULT_MAX_ARCHIVE_FILES = 5_000


class WorkspaceMaterializationError(RuntimeError):
    """Raised when a full repository snapshot cannot be materialized at head_sha."""


class EphemeralIsolatedWorkspace(IsolatedWorkspace):
    """Temporary credential-free isolated workspace that cleans up its temp dir after use."""

    def __init__(self, root: Path, *, max_patch_bytes: int = 65_536) -> None:
        super().__init__(root, max_patch_bytes=max_patch_bytes)
        self._cleaned = False

    def cleanup(self) -> None:
        """Delete the ephemeral temporary directory on the host."""
        if not self._cleaned:
            shutil.rmtree(self.root, ignore_errors=True)
            self._cleaned = True


def _detect_single_root_prefix(members: list[tarfile.TarInfo]) -> str | None:
    """Detect GitHub-style single top-level wrapper folder (e.g. 'owner-repo-sha/')."""
    top_segments: set[str] = set()
    for member in members:
        cleaned = member.name.replace("\\", "/").strip().lstrip("./").lstrip("/")
        if not cleaned or cleaned == "pax_global_header":
            continue
        first_segment = cleaned.split("/", 1)[0]
        top_segments.add(first_segment)
        if len(top_segments) > 1:
            return None

    if len(top_segments) != 1:
        return None
    root_seg = next(iter(top_segments))
    # Only strip if at least one nested path exists underneath that top-level folder
    has_nested = any(
        "/" in m.name.replace("\\", "/").strip().lstrip("./").lstrip("/") for m in members
    )
    return root_seg if has_nested else None


def safe_extract_tarball(
    archive_bytes: bytes,
    dest_root: Path,
    *,
    max_total_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
    max_files: int = DEFAULT_MAX_ARCHIVE_FILES,
) -> list[str]:
    """Safely extract a repository tarball into dest_root with strict security guards.

    Protections:
      - Rejects symlinks, hard links, devices, and FIFOs.
      - Rejects absolute paths, '..' path traversal, and resolved path escapes.
      - Skips any '.git/' metadata entries so no Git config/credentials exist in workspace.
      - Enforces file count and uncompressed byte-size ceilings against archive bombs.
    """
    resolved_root = dest_root.resolve()
    extracted_files: list[str] = []
    total_written = 0

    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tf:
            members = tf.getmembers()
            strip_prefix = _detect_single_root_prefix(members)

            for member in members:
                raw_name = member.name.replace("\\", "/").strip()
                if not raw_name or raw_name == "pax_global_header":
                    continue
                if raw_name.startswith("/") or (len(raw_name) >= 2 and raw_name[1] == ":"):
                    raise WorkspaceSecurityError(
                        f"Archive member has forbidden absolute path: '{member.name}'"
                    )

                cleaned = raw_name
                while cleaned.startswith("./"):
                    cleaned = cleaned[2:]
                if not cleaned:
                    continue

                raw_parts = [p for p in cleaned.split("/") if p]
                if any(p == ".." for p in raw_parts):
                    raise WorkspaceSecurityError(
                        f"Archive member contains path traversal ('..'): '{member.name}'"
                    )

                if strip_prefix is not None:
                    if cleaned == strip_prefix:
                        continue
                    prefix_with_slash = f"{strip_prefix}/"
                    cleaned = cleaned.removeprefix(prefix_with_slash)
                    if not cleaned:
                        continue

                rel_posix = posixpath.normpath(cleaned)
                if rel_posix in {".", ""}:
                    continue
                parts = rel_posix.split("/")
                if any(p == ".." for p in parts):
                    raise WorkspaceSecurityError(
                        f"Archive member escapes root after normalization: '{member.name}'"
                    )
                if parts[0] == ".git":
                    continue

                if member.issym() or member.islnk():
                    raise WorkspaceSecurityError(
                        f"Archive member symlink/hardlink is forbidden: '{member.name}'"
                    )
                if member.isdir():
                    continue
                if not member.isfile():
                    raise WorkspaceSecurityError(
                        f"Unsupported non-regular archive entry: '{member.name}'"
                    )

                if len(extracted_files) >= max_files:
                    raise WorkspaceSecurityError(
                        f"Archive exceeds maximum allowed file count ({max_files})"
                    )
                if member.size < 0 or total_written + member.size > max_total_bytes:
                    raise WorkspaceSecurityError(
                        f"Archive exceeds maximum uncompressed size limit ({max_total_bytes} bytes)"
                    )

                dest_path = (resolved_root / rel_posix).resolve()
                try:
                    dest_path.relative_to(resolved_root)
                except ValueError as exc:
                    raise WorkspaceSecurityError(
                        f"Extracted file escapes workspace root: '{member.name}'"
                    ) from exc

                src_stream = tf.extractfile(member)
                if src_stream is None:
                    continue

                dest_path.parent.mkdir(parents=True, exist_ok=True)
                with src_stream, dest_path.open("wb") as out_fp:
                    while True:
                        chunk = src_stream.read(65_536)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > max_total_bytes:
                            raise WorkspaceSecurityError(
                                f"Archive stream exceeded size limit ({max_total_bytes} bytes)"
                            )
                        out_fp.write(chunk)

                extracted_files.append(rel_posix)
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise WorkspaceMaterializationError(
            f"Failed to extract repository archive: {exc}"
        ) from exc

    return extracted_files


class GitProviderWorkspaceFactory:
    """Materializes a complete, credential-free repository snapshot at a pinned PR head SHA.

    Security boundary:
      - Downloads the full repository archive at the exact ``head_sha`` so unchanged modules,
        tests, and project configs are present for trustworthy verification.
      - Always extracts into a brand-new ephemeral temp directory (never arbitrary host paths).
      - Contains NO ``.git`` directory and NO push/approve/merge credentials.
      - Rejects symlinks, path traversal, special files, and oversized archives.
    """

    def __init__(
        self,
        *,
        git_provider: GitProvider,
        max_patch_bytes: int = 65_536,
        max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
        max_archive_files: int = DEFAULT_MAX_ARCHIVE_FILES,
        base_temp_dir: Path | None = None,
    ) -> None:
        self._git_provider = git_provider
        self._max_patch_bytes = max_patch_bytes
        self._max_archive_bytes = max_archive_bytes
        self._max_archive_files = max_archive_files
        self._base_temp_dir = base_temp_dir

    async def __call__(
        self, repo_full_name: str, pr_number: int, head_sha: str
    ) -> EphemeralIsolatedWorkspace:
        temp_root = Path(
            tempfile.mkdtemp(
                prefix=f"mergegate_pr{pr_number}_",
                dir=str(self._base_temp_dir) if self._base_temp_dir else None,
            )
        )
        try:
            archive_bytes = await self._git_provider.download_repo_archive(
                repo_full_name, head_sha
            )
            if not archive_bytes:
                raise WorkspaceMaterializationError(
                    f"Unable to download full repository archive for "
                    f"{repo_full_name}@{head_sha}; refusing to validate partial workspace"
                )

            safe_extract_tarball(
                archive_bytes,
                temp_root,
                max_total_bytes=self._max_archive_bytes,
                max_files=self._max_archive_files,
            )
            return EphemeralIsolatedWorkspace(
                temp_root,
                max_patch_bytes=self._max_patch_bytes,
            )
        except Exception:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise
