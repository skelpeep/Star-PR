from __future__ import annotations

import io
import posixpath
import shutil
import tarfile
import tempfile
from pathlib import Path

from app.agents.steward import IsolatedWorkspace, WorkspaceSecurityError
from app.providers.base import GitProvider

DEFAULT_MAX_COMPRESSED_ARCHIVE_BYTES = 20 * 1024 * 1024  # 20 MiB compressed download cap
DEFAULT_MAX_ARCHIVE_BYTES = 50 * 1024 * 1024  # 50 MiB uncompressed extraction cap
DEFAULT_MAX_ARCHIVE_FILES = 5_000
DEFAULT_MAX_ARCHIVE_MEMBERS = 10_000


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


def _promote_extracted_tree(staging_root: Path, dest_root: Path) -> list[str]:
    """Promote files from staging_root to dest_root, stripping a single GitHub wrapper folder."""
    top_entries = list(staging_root.iterdir())
    if len(top_entries) == 1 and top_entries[0].is_dir():
        source_root = top_entries[0]
    else:
        source_root = staging_root

    final_files: list[str] = []
    for item in sorted(source_root.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(source_root).as_posix()
        target = (dest_root / rel).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(item), str(target))
        final_files.append(rel)

    shutil.rmtree(staging_root, ignore_errors=True)
    return final_files


def safe_extract_tarball(
    archive_bytes: bytes,
    dest_root: Path,
    *,
    max_total_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
    max_files: int = DEFAULT_MAX_ARCHIVE_FILES,
    max_members: int | None = None,
) -> list[str]:
    """Stream-extract a repository tarball without pre-loading all TarInfo members.

    Protections:
      - Streams members one-by-one via ``tarfile.open(..., mode="r|*")`` (never calls ``getmembers()``).
      - Aborts immediately if member count, file count, or uncompressed bytes hit limits.
      - Rejects symlinks, hard links, devices, and FIFOs.
      - Rejects absolute paths, '..' path traversal, and resolved path escapes.
      - Skips any '.git/' metadata entries so no Git config/credentials exist in workspace.
    """
    resolved_root = dest_root.resolve()
    resolved_root.mkdir(parents=True, exist_ok=True)
    staging_root = Path(tempfile.mkdtemp(prefix=".extract_", dir=str(resolved_root))).resolve()
    member_limit = max_members if max_members is not None else max(max_files * 2, DEFAULT_MAX_ARCHIVE_MEMBERS)

    members_seen = 0
    files_extracted = 0
    total_written = 0

    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r|*") as tf:
            for member in tf:
                members_seen += 1
                if members_seen > member_limit:
                    raise WorkspaceSecurityError(
                        f"Archive exceeded maximum member count ({member_limit})"
                    )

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

                rel_posix = posixpath.normpath(cleaned)
                if rel_posix in {".", ""}:
                    continue
                parts = rel_posix.split("/")
                if any(p == ".." for p in parts):
                    raise WorkspaceSecurityError(
                        f"Archive member escapes root after normalization: '{member.name}'"
                    )
                if ".git" in parts[:2]:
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

                files_extracted += 1
                if files_extracted > max_files:
                    raise WorkspaceSecurityError(
                        f"Archive exceeds maximum allowed file count ({max_files})"
                    )
                if member.size < 0 or total_written + member.size > max_total_bytes:
                    raise WorkspaceSecurityError(
                        f"Archive exceeds maximum uncompressed size limit ({max_total_bytes} bytes)"
                    )

                dest_path = (staging_root / rel_posix).resolve()
                try:
                    dest_path.relative_to(staging_root)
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

        return _promote_extracted_tree(staging_root, resolved_root)
    except WorkspaceSecurityError:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise
    except (tarfile.TarError, EOFError, OSError) as exc:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise WorkspaceMaterializationError(
            f"Failed to extract repository archive: {exc}"
        ) from exc


class GitProviderWorkspaceFactory:
    """Materializes a complete, credential-free repository snapshot at a pinned PR head SHA.

    Security boundary:
      - Stream-downloads the full repository archive at ``head_sha`` with a compressed byte cap.
      - Stream-extracts members one-by-one without loading all headers into memory.
      - Always extracts into a brand-new ephemeral temp directory (never arbitrary host paths).
      - Contains NO ``.git`` directory and NO push/approve/merge credentials.
      - Rejects symlinks, path traversal, special files, and oversized archives.
    """

    def __init__(
        self,
        *,
        git_provider: GitProvider,
        max_patch_bytes: int = 65_536,
        max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_ARCHIVE_BYTES,
        max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
        max_archive_files: int = DEFAULT_MAX_ARCHIVE_FILES,
        base_temp_dir: Path | None = None,
    ) -> None:
        self._git_provider = git_provider
        self._max_patch_bytes = max_patch_bytes
        self._max_compressed_bytes = max_compressed_bytes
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
            try:
                archive_bytes = await self._git_provider.download_repo_archive(
                    repo_full_name,
                    head_sha,
                    max_compressed_bytes=self._max_compressed_bytes,
                )
            except ValueError as exc:
                raise WorkspaceSecurityError(str(exc)) from exc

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
