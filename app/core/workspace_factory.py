from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from app.agents.steward import IsolatedWorkspace, WorkspaceSecurityError
from app.providers.base import GitProvider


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


class GitProviderWorkspaceFactory:
    """Materializes a credential-free ephemeral workspace for a PR head SHA via GitProvider.

    Security boundary:
      - Always creates a brand-new temp directory (never mounts arbitrary host repo dirs).
      - Contains NO ``.git`` directory and NO push/approve/merge credentials.
      - Uses safe relative path validation before writing any fetched file.
    """

    def __init__(
        self,
        *,
        git_provider: GitProvider,
        max_patch_bytes: int = 65_536,
        base_temp_dir: Path | None = None,
    ) -> None:
        self._git_provider = git_provider
        self._max_patch_bytes = max_patch_bytes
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
            diff = await self._git_provider.get_pr_diff(repo_full_name, pr_number)
            candidate_files = [
                f.filename for f in diff.files if f.status != "removed"
            ]
            # Include pyproject.toml (if present) so linters/pytest know project settings
            if "pyproject.toml" not in candidate_files:
                candidate_files.append("pyproject.toml")

            for rel_path in candidate_files:
                cleaned = rel_path.replace("\\", "/").strip().lstrip("/")
                if not cleaned or ".." in cleaned.split("/") or cleaned.startswith(".git/"):
                    continue
                content = await self._git_provider.get_file_content(
                    repo_full_name, cleaned, ref=head_sha
                )
                if content is None:
                    continue
                dest = (temp_root / cleaned).resolve()
                try:
                    dest.relative_to(temp_root.resolve())
                except ValueError as exc:
                    raise WorkspaceSecurityError(
                        f"Materialized file path escapes temp workspace: {rel_path}"
                    ) from exc
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")

            return EphemeralIsolatedWorkspace(
                temp_root,
                max_patch_bytes=self._max_patch_bytes,
            )
        except Exception:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise
