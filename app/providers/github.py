from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx

from app.providers.base import ChangedFile, GitProvider, PRComment, PRDiff, WebhookEvent

SUPPORTED_PR_ACTIONS = frozenset({"opened", "synchronize", "reopened"})


class GitHubAPIError(RuntimeError):
    """Raised when a GitHub REST API request fails unexpectedly."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"GitHub API error ({status_code}): {message}")
        self.status_code = status_code
        self.message = message


def _get_header_ci(headers: Mapping[str, str], key: str) -> str | None:
    """Case-insensitive header lookup."""
    target = key.lower()
    for header_key, header_val in headers.items():
        if header_key.lower() == target:
            return header_val
    return None


class GitHubProvider(GitProvider):
    """GitHub REST API & Webhook adapter implementing GitProvider."""

    provider_name: str = "github"

    def __init__(
        self,
        *,
        token: str = "",
        webhook_secret: str = "",
        api_base_url: str = "https://api.github.com",
        timeout_seconds: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = token
        self._webhook_secret = webhook_secret
        self._api_base_url = api_base_url.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=self._api_base_url,
            timeout=timeout_seconds,
            headers=self._default_headers(),
        )

    def _default_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "MergeGate/0.1.0",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _build_url(self, path: str) -> str:
        if self._owns_client:
            return path
        return f"{self._api_base_url}{path}"

    def _request_headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers = self._default_headers()
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _raise_for_error(response: httpx.Response) -> None:
        if response.is_success:
            return
        try:
            body = response.json()
            msg = str(body.get("message", response.text))
        except (ValueError, AttributeError):
            msg = response.text
        raise GitHubAPIError(response.status_code, msg)

    def verify_webhook_signature(self, payload: bytes, headers: Mapping[str, str]) -> bool:
        """Verify X-Hub-Signature-256 HMAC-SHA256 signature using constant-time comparison."""
        if not self._webhook_secret:
            return False

        signature = _get_header_ci(headers, "X-Hub-Signature-256")
        if not signature or not signature.startswith("sha256="):
            return False

        provided_digest = signature.removeprefix("sha256=").strip()
        expected_digest = hmac.new(
            self._webhook_secret.encode("utf-8"),
            payload,
            hashlib.sha256,
        ).hexdigest()

        return hmac.compare_digest(expected_digest, provided_digest)

    def parse_webhook_event(
        self, payload: bytes, headers: Mapping[str, str]
    ) -> WebhookEvent | None:
        """Parse GitHub pull_request webhook events into a normalized WebhookEvent."""
        event_type = (_get_header_ci(headers, "X-GitHub-Event") or "").strip()
        if event_type != "pull_request":
            return None

        data: dict[str, Any] = json.loads(payload.decode("utf-8"))
        action = str(data.get("action", "")).strip()
        if action not in SUPPORTED_PR_ACTIONS:
            return None

        pr = data.get("pull_request")
        repo = data.get("repository")
        if pr is None or repo is None:
            raise ValueError(
                "Invalid GitHub pull_request webhook payload: missing pull_request/repository"
            )
        if not isinstance(pr, dict) or not isinstance(repo, dict):
            raise TypeError(
                "Invalid GitHub pull_request webhook payload: pull_request/repository must be objects"
            )

        head = pr.get("head") or {}
        base = pr.get("base") or {}
        user = pr.get("user") or {}

        repo_full_name = str(repo.get("full_name", "")).strip()
        pr_number = int(pr["number"])
        head_sha = str(head.get("sha", "")).strip()
        if not repo_full_name or not head_sha:
            raise ValueError("Invalid GitHub pull_request payload: missing repo full_name or head sha")

        raw_base_sha = str(base.get("sha", "")).strip()
        return WebhookEvent(
            provider=self.provider_name,
            delivery_id=_get_header_ci(headers, "X-GitHub-Delivery"),
            event_type=event_type,
            action=action,
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            head_sha=head_sha,
            base_branch=str(base.get("ref", "main")),
            base_sha=raw_base_sha or None,
            head_branch=str(head.get("ref", "")),
            title=str(pr.get("title", "")),
            author=str(user.get("login", "")),
            raw_payload=data,
        )

    async def get_pr_diff(self, repo_full_name: str, pr_number: int) -> PRDiff:
        """Fetch PR metadata, unified diff text, and changed files list from GitHub."""
        pr_meta_resp = await self._client.get(
            self._build_url(f"/repos/{repo_full_name}/pulls/{pr_number}"),
            headers=self._request_headers(),
        )
        self._raise_for_error(pr_meta_resp)
        pr_meta: dict[str, Any] = pr_meta_resp.json()
        head_sha = str((pr_meta.get("head") or {}).get("sha", ""))

        diff_resp = await self._client.get(
            self._build_url(f"/repos/{repo_full_name}/pulls/{pr_number}"),
            headers=self._request_headers({"Accept": "application/vnd.github.v3.diff"}),
        )
        self._raise_for_error(diff_resp)
        raw_diff = diff_resp.text

        files: list[ChangedFile] = []
        page = 1
        per_page = 100
        while True:
            files_resp = await self._client.get(
                self._build_url(f"/repos/{repo_full_name}/pulls/{pr_number}/files"),
                params={"per_page": per_page, "page": page},
                headers=self._request_headers(),
            )
            self._raise_for_error(files_resp)
            batch: list[dict[str, Any]] = files_resp.json()
            for item in batch:
                files.append(
                    ChangedFile(
                        filename=str(item["filename"]),
                        status=str(item.get("status", "modified")),
                        additions=int(item.get("additions", 0)),
                        deletions=int(item.get("deletions", 0)),
                        changes=int(item.get("changes", 0)),
                        patch=item.get("patch"),
                    )
                )
            if len(batch) < per_page:
                break
            page += 1

        total_additions = sum(f.additions for f in files)
        total_deletions = sum(f.deletions for f in files)

        return PRDiff(
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            head_sha=head_sha,
            raw_diff=raw_diff,
            files=files,
            total_additions=total_additions,
            total_deletions=total_deletions,
        )

    async def post_comment(self, repo_full_name: str, pr_number: int, body: str) -> PRComment:
        """Post an issue/PR comment via GitHub REST API."""
        resp = await self._client.post(
            self._build_url(f"/repos/{repo_full_name}/issues/{pr_number}/comments"),
            json={"body": body},
            headers=self._request_headers(),
        )
        self._raise_for_error(resp)
        payload: dict[str, Any] = resp.json()
        return PRComment(
            id=str(payload["id"]),
            body=str(payload.get("body", body)),
            url=str(payload.get("html_url", "")),
        )

    async def get_file_content(
        self, repo_full_name: str, file_path: str, ref: str
    ) -> str | None:
        """Fetch UTF-8 decoded repository file content at ref; returns None if HTTP 404."""
        encoded_path = quote(file_path.lstrip("/"), safe="/")
        resp = await self._client.get(
            self._build_url(f"/repos/{repo_full_name}/contents/{encoded_path}"),
            params={"ref": ref},
            headers=self._request_headers(),
        )
        if resp.status_code == 404:
            return None
        self._raise_for_error(resp)

        payload: dict[str, Any] = resp.json()
        if payload.get("type") != "file":
            return None

        content_raw = payload.get("content", "")
        encoding = payload.get("encoding", "")
        if encoding == "base64":
            decoded_bytes = base64.b64decode(content_raw)
            return decoded_bytes.decode("utf-8")
        return str(content_raw)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
