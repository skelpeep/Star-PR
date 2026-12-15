from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field


class ChangedFile(BaseModel):
    """Metadata and patch for a single file modified in a pull request."""

    filename: str
    previous_filename: str | None = None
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


class CICheckItem(BaseModel):
    """Single CI check run or commit status entry."""

    name: str
    status: str
    conclusion: str | None = None
    details_url: str = ""


class CIStatus(BaseModel):
    """Aggregated remote CI status for a commit SHA."""

    state: Literal["pending", "success", "failure", "unknown"] = "unknown"
    total_checks: int = 0
    passed_checks: int = 0
    failed_checks: int = 0
    pending_checks: int = 0
    checks: list[CICheckItem] = Field(default_factory=list)


class PRReviewActionResult(BaseModel):
    """Result of submitting a PR review action (APPROVE / REQUEST_CHANGES)."""

    id: str
    state: str
    body: str
    url: str = ""


class WebhookEvent(BaseModel):
    """Normalized pull request or CI webhook event across Git providers."""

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
    ci_conclusion: str | None = None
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
        """Parse and normalize a supported PR/CI webhook event, or return None if ignored."""

    def parse_webhook_events(
        self, payload: bytes, headers: Mapping[str, str]
    ) -> list[WebhookEvent]:
        """Parse all normalized events from a webhook payload (supports multi-PR CI events)."""
        event = self.parse_webhook_event(payload, headers)
        return [event] if event is not None else []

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

    async def download_repo_archive(
        self,
        repo_full_name: str,
        ref: str,
        *,
        max_compressed_bytes: int | None = None,
    ) -> bytes | None:
        """Download a full repository tarball (.tar.gz) snapshot with compressed size limit."""
        return None

    async def find_comment_by_marker(
        self, repo_full_name: str, pr_number: int, marker: str
    ) -> PRComment | None:
        """Search existing PR comments for an embedded idempotency marker (crash reconciliation)."""
        return None

    async def find_review_by_marker(
        self, repo_full_name: str, pr_number: int, marker: str
    ) -> PRReviewActionResult | None:
        """Search existing PR reviews for an embedded idempotency marker (crash reconciliation)."""
        return None

    @abstractmethod
    async def get_ci_status(self, repo_full_name: str, ref: str) -> CIStatus:
        """Fetch aggregated remote CI check status for the given Git ref/SHA."""

    @abstractmethod
    async def approve_pr(
        self, repo_full_name: str, pr_number: int, body: str
    ) -> PRReviewActionResult:
        """Submit an APPROVE review on the pull request (enforce mode only)."""

    @abstractmethod
    async def request_changes(
        self, repo_full_name: str, pr_number: int, body: str
    ) -> PRReviewActionResult:
        """Submit a REQUEST_CHANGES review on the pull request (enforce mode only)."""

    @abstractmethod
    async def add_labels(
        self, repo_full_name: str, pr_number: int, labels: list[str]
    ) -> list[str]:
        """Attach governance labels to the pull request."""

    async def aclose(self) -> None:
        """Close any underlying network resources."""
        return
