from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx

from app.providers.base import (
    ChangedFile,
    CICheckItem,
    CIStatus,
    GitProvider,
    PRComment,
    PRDiff,
    PRReviewActionResult,
    WebhookEvent,
)

SUPPORTED_PR_ACTIONS = frozenset({"opened", "synchronize", "reopened"})
SUPPORTED_CI_EVENTS = frozenset({"check_suite", "workflow_run"})
FAILING_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
)
PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})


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
            "User-Agent": "MergeGate/0.4.0",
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
        """Parse the primary GitHub pull_request, check_suite, or workflow_run event."""
        events = self.parse_webhook_events(payload, headers)
        return events[0] if events else None

    def parse_webhook_events(
        self, payload: bytes, headers: Mapping[str, str]
    ) -> list[WebhookEvent]:
        """Parse all normalized events from a GitHub webhook (supports multi-PR CI events)."""
        event_type = (_get_header_ci(headers, "X-GitHub-Event") or "").strip()
        if event_type == "pull_request":
            pr_event = self._parse_pull_request_event(payload, headers)
            return [pr_event] if pr_event is not None else []
        if event_type in SUPPORTED_CI_EVENTS:
            return self._parse_ci_events(event_type, payload, headers)
        return []

    def _parse_pull_request_event(
        self, payload: bytes, headers: Mapping[str, str]
    ) -> WebhookEvent | None:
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
            event_type="pull_request",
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

    def _parse_ci_events(
        self, event_type: str, payload: bytes, headers: Mapping[str, str]
    ) -> list[WebhookEvent]:
        data: dict[str, Any] = json.loads(payload.decode("utf-8"))
        action = str(data.get("action", "")).strip()
        if action != "completed":
            return []

        container = data.get(event_type)
        repo = data.get("repository")
        if container is None or repo is None:
            raise ValueError(
                f"Invalid GitHub {event_type} webhook payload: missing {event_type}/repository"
            )
        if not isinstance(container, dict) or not isinstance(repo, dict):
            raise TypeError(
                f"Invalid GitHub {event_type} webhook payload: {event_type}/repository must be objects"
            )

        pull_requests = container.get("pull_requests") or []
        if not pull_requests or not isinstance(pull_requests, list):
            return []

        repo_full_name = str(repo.get("full_name", "")).strip()
        container_head_sha = str(container.get("head_sha") or "").strip()
        delivery_id = _get_header_ci(headers, "X-GitHub-Delivery")
        conclusion = container.get("conclusion")
        conclusion_str = str(conclusion) if conclusion is not None else None
        author = str((data.get("sender") or {}).get("login", ""))
        title = str(container.get("display_title") or container.get("name") or "")

        events: list[WebhookEvent] = []
        seen_prs: set[int] = set()
        for pr_item in pull_requests:
            if not isinstance(pr_item, dict) or "number" not in pr_item:
                continue
            pr_number = int(pr_item["number"])
            if pr_number in seen_prs:
                continue
            seen_prs.add(pr_number)

            head_obj = pr_item.get("head") or {}
            base_obj = pr_item.get("base") or {}
            head_sha = container_head_sha or str(head_obj.get("sha") or "").strip()
            if not repo_full_name or not head_sha:
                raise ValueError(f"Invalid GitHub {event_type} payload: missing repo or head_sha")

            raw_base_sha = str(base_obj.get("sha", "")).strip()
            events.append(
                WebhookEvent(
                    provider=self.provider_name,
                    delivery_id=delivery_id,
                    event_type=event_type,
                    action=action,
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    base_branch=str(base_obj.get("ref", "main")),
                    base_sha=raw_base_sha or None,
                    head_branch=str(container.get("head_branch") or head_obj.get("ref") or ""),
                    title=title,
                    author=author,
                    ci_conclusion=conclusion_str,
                    raw_payload=data,
                )
            )
        return events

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
                prev_name = item.get("previous_filename")
                files.append(
                    ChangedFile(
                        filename=str(item["filename"]),
                        previous_filename=str(prev_name) if prev_name else None,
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

        payload: Any = resp.json()
        if not isinstance(payload, dict) or payload.get("type") != "file":
            return None

        content_raw = payload.get("content", "")
        encoding = payload.get("encoding", "")
        if encoding == "base64":
            try:
                decoded_bytes = base64.b64decode(content_raw)
                return decoded_bytes.decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return None
        return str(content_raw)

    async def download_repo_archive(
        self,
        repo_full_name: str,
        ref: str,
        *,
        max_compressed_bytes: int | None = None,
    ) -> bytes | None:
        """Stream-download full repository gzip tarball enforcing an upfront compressed byte cap."""
        limit = max_compressed_bytes if max_compressed_bytes is not None else 20 * 1024 * 1024
        encoded_ref = quote(ref.strip(), safe="")
        chunks: list[bytes] = []
        total_read = 0

        async with self._client.stream(
            "GET",
            self._build_url(f"/repos/{repo_full_name}/tarball/{encoded_ref}"),
            headers=self._request_headers({"Accept": "application/vnd.github+json"}),
            follow_redirects=True,
        ) as resp:
            if resp.status_code == 404:
                return None
            if not resp.is_success:
                await resp.aread()
                self._raise_for_error(resp)

            content_len = resp.headers.get("Content-Length")
            if content_len is not None:
                try:
                    if int(content_len) > limit:
                        raise ValueError(
                            f"Repository archive Content-Length ({content_len} bytes) "
                            f"exceeds compressed limit ({limit} bytes)"
                        )
                except ValueError as exc:
                    if "exceeds compressed limit" in str(exc):
                        raise

            async for chunk in resp.aiter_bytes(chunk_size=65_536):
                total_read += len(chunk)
                if total_read > limit:
                    raise ValueError(
                        f"Repository archive stream exceeded compressed limit ({limit} bytes)"
                    )
                chunks.append(chunk)

        return b"".join(chunks)

    async def find_comment_by_marker(
        self, repo_full_name: str, pr_number: int, marker: str
    ) -> PRComment | None:
        """Scan paginated PR comments for an existing idempotency marker."""
        page = 1
        per_page = 100
        while True:
            resp = await self._client.get(
                self._build_url(f"/repos/{repo_full_name}/issues/{pr_number}/comments"),
                params={"per_page": per_page, "page": page},
                headers=self._request_headers(),
            )
            if resp.status_code == 404:
                return None
            self._raise_for_error(resp)
            batch: list[dict[str, Any]] = resp.json()
            for item in batch:
                body = str(item.get("body", ""))
                if marker in body:
                    return PRComment(
                        id=str(item["id"]),
                        body=body,
                        url=str(item.get("html_url", "")),
                    )
            if len(batch) < per_page:
                break
            page += 1
        return None

    async def find_review_by_marker(
        self, repo_full_name: str, pr_number: int, marker: str
    ) -> PRReviewActionResult | None:
        """Scan paginated PR reviews for an existing idempotency marker."""
        page = 1
        per_page = 100
        while True:
            resp = await self._client.get(
                self._build_url(f"/repos/{repo_full_name}/pulls/{pr_number}/reviews"),
                params={"per_page": per_page, "page": page},
                headers=self._request_headers(),
            )
            if resp.status_code == 404:
                return None
            self._raise_for_error(resp)
            batch: list[dict[str, Any]] = resp.json()
            for item in batch:
                body = str(item.get("body", ""))
                if marker in body:
                    return PRReviewActionResult(
                        id=str(item["id"]),
                        state=str(item.get("state", "")),
                        body=body,
                        url=str(item.get("html_url", "")),
                    )
            if len(batch) < per_page:
                break
            page += 1
        return None

    async def get_ci_status(self, repo_full_name: str, ref: str) -> CIStatus:
        """Fetch and aggregate ALL paginated GitHub Check Runs for a commit ref."""
        raw_runs: list[dict[str, Any]] = []
        page = 1
        per_page = 100

        while True:
            resp = await self._client.get(
                self._build_url(f"/repos/{repo_full_name}/commits/{ref}/check-runs"),
                params={"per_page": per_page, "page": page},
                headers=self._request_headers(),
            )
            if resp.status_code == 404:
                if page == 1:
                    return CIStatus(state="unknown")
                break
            self._raise_for_error(resp)

            payload: dict[str, Any] = resp.json()
            batch: list[dict[str, Any]] = payload.get("check_runs") or []
            raw_runs.extend(batch)
            if len(batch) < per_page:
                break
            page += 1

        if not raw_runs:
            return CIStatus(state="unknown")

        checks: list[CICheckItem] = []
        passed = 0
        failed = 0
        pending = 0

        for run in raw_runs:
            status_val = str(run.get("status", "queued")).lower()
            conclusion_raw = run.get("conclusion")
            conclusion_val = str(conclusion_raw).lower() if conclusion_raw is not None else None
            checks.append(
                CICheckItem(
                    name=str(run.get("name", "unnamed")),
                    status=status_val,
                    conclusion=conclusion_val,
                    details_url=str(run.get("details_url") or run.get("html_url") or ""),
                )
            )
            if status_val != "completed":
                pending += 1
            elif conclusion_val in PASSING_CONCLUSIONS:
                passed += 1
            elif conclusion_val in FAILING_CONCLUSIONS:
                failed += 1
            else:
                pending += 1

        if failed > 0:
            overall: str = "failure"
        elif pending > 0:
            overall = "pending"
        elif passed > 0:
            overall = "success"
        else:
            overall = "unknown"

        return CIStatus(
            state=overall,  # type: ignore[arg-type]
            total_checks=len(checks),
            passed_checks=passed,
            failed_checks=failed,
            pending_checks=pending,
            checks=checks,
        )

    async def _submit_review(
        self,
        repo_full_name: str,
        pr_number: int,
        *,
        event: str,
        body: str,
    ) -> PRReviewActionResult:
        resp = await self._client.post(
            self._build_url(f"/repos/{repo_full_name}/pulls/{pr_number}/reviews"),
            json={"event": event, "body": body},
            headers=self._request_headers(),
        )
        self._raise_for_error(resp)
        payload: dict[str, Any] = resp.json()
        return PRReviewActionResult(
            id=str(payload["id"]),
            state=str(payload.get("state", event)),
            body=str(payload.get("body", body)),
            url=str(payload.get("html_url", "")),
        )

    async def approve_pr(
        self, repo_full_name: str, pr_number: int, body: str
    ) -> PRReviewActionResult:
        """Submit an APPROVE pull request review."""
        return await self._submit_review(repo_full_name, pr_number, event="APPROVE", body=body)

    async def request_changes(
        self, repo_full_name: str, pr_number: int, body: str
    ) -> PRReviewActionResult:
        """Submit a REQUEST_CHANGES pull request review."""
        return await self._submit_review(
            repo_full_name, pr_number, event="REQUEST_CHANGES", body=body
        )

    async def add_labels(
        self, repo_full_name: str, pr_number: int, labels: list[str]
    ) -> list[str]:
        """Attach labels to a pull request."""
        if not labels:
            return []
        resp = await self._client.post(
            self._build_url(f"/repos/{repo_full_name}/issues/{pr_number}/labels"),
            json={"labels": labels},
            headers=self._request_headers(),
        )
        self._raise_for_error(resp)
        payload = resp.json()
        if isinstance(payload, list):
            return [str(item.get("name", "")) for item in payload if isinstance(item, dict)]
        return list(labels)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
