from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field


class ChangedFile(BaseModel):
    """Metadata and patch for a single file modified in a pull request."""

    filename: str
    status: str = "modified"
    additions: int = 0
    deletions: int = 0
    changes: int = 0
    patch: str | None = None


class PRDiff(BaseModel):
    """Structured pull request diff returned by a GitProvider."""

    repo_full_name: str
    pr_number: int
    head_sha: str
    raw_diff: str
    files: list[ChangedFile] = Field(default_factory=list)
    total_additions: int = 0
    total_deletions: int = 0

    @property
    def total_changed_lines(self) -> int:
        return self.total_additions + self.total_deletions


class PRComment(BaseModel):
    """Represents a comment created on a pull request."""

    id: str
    body: str
    url: str = ""


class WebhookEvent(BaseModel):
    """Normalized pull request webhook event across Git providers."""

    provider: str
    delivery_id: str | None = None
    event_type: str
    action: str
    repo_full_name: str
    pr_number: int
    head_sha: str
    base_branch: str = "main"
    base_sha: str | None = None
    head_branch: str = ""
    title: str = ""
    author: str = ""
    raw_payload: dict[str, Any] = Field(default_factory=dict)


class GitProvider(ABC):
    """Abstract interface for Git hosting platforms (GitHub, GitLab, etc.)."""

    provider_name: str

    @abstractmethod
    def verify_webhook_signature(self, payload: bytes, headers: Mapping[str, str]) -> bool:
        """Verify authenticity of an incoming webhook payload using provider signature headers."""

    @abstractmethod
    def parse_webhook_event(
        self, payload: bytes, headers: Mapping[str, str]
    ) -> WebhookEvent | None:
        """Parse and normalize a supported PR webhook event, or return None if ignored."""

    @abstractmethod
    async def get_pr_diff(self, repo_full_name: str, pr_number: int) -> PRDiff:
        """Fetch raw unified diff and changed file list for a pull request."""

    @abstractmethod
    async def post_comment(self, repo_full_name: str, pr_number: int, body: str) -> PRComment:
        """Post a Markdown comment on the pull request."""

    @abstractmethod
    async def get_file_content(
        self, repo_full_name: str, file_path: str, ref: str
    ) -> str | None:
        """Fetch UTF-8 content of a file at the given Git ref, or None if not found."""

    async def aclose(self) -> None:
        """Close any underlying network resources."""
        return
